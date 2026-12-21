import unittest

from hardware_claw.contracts.review_simulation import PrepareExperimentInput
from hardware_claw.contracts.simulation_mcp import InspectSimulationInput
from hardware_claw.stages.experiment_compiler import (check_interval_plan, check_interval_roles,
    compile_experiment, execution_spec, interval_notes, interval_scope, timeline, timing_notes)


class CompilerTests(unittest.TestCase):
    def setUp(self):
        self.context = {"project_version": 2, "io_map": {"inputs": {
            "key.pressed": {"action": "set", "operation": "wokwi_set_control", "range": [0, 1],
                            "type": "int", "arguments": {"partId": "key", "control": "pressed"}},
            "dial.x": {"action": "set", "operation": "wokwi_set_control", "range": [-1, 1],
                       "arguments": {"partId": "dial", "control": "x"}}},
            "outputs": {"serial": {"operation": "wokwi_read_serial", "arguments": {"clear": True}}}},
            "capabilities": {"observability": {"events": {"edge": {"contains": "[edge]", "clock_prefix": "ts="}}}}}
        self.press = dict(id="tap", op="press", channel="key.pressed", duration_ms=120)
        self.gate = dict(id="seen", op="wait_event", event="edge", timeout_ms=5000)
        self.sample = dict(id="log", op="observe", duration_ms=1500)

    def compile(self, steps, stimulus="tap", evidence=("log",)):
        req = PrepareExperimentInput(objective="test", steps=steps, checks=[dict(
            behavior_id="B1", stimulus=stimulus, evidence=list(evidence), comparison="compare")])
        return compile_experiment(self.context, req.model_dump()["steps"], req.model_dump()["checks"])

    def test_auto_release_and_pulse_restore(self):
        pulse = dict(id="p", op="pulse", channel="dial.x", duration_ms=11000, value=0.7, restore=-1)
        actions, _, _ = self.compile([self.press, pulse, self.sample])
        self.assertEqual([a["arguments"].get("value") for a in actions[:-1]], [1, None, 0, .7, None, None, -1])
        self.assertEqual(actions[-1]["arguments"]["since_action"], 3)
        for broken in [pulse | {"restore": None}, pulse | {"restore": 2}, self.press | {"channel": "dial.x"}]:
            with self.assertRaises(ValueError):
                self.compile([self.press, broken | {"id": "bad"}, self.sample])

    def test_wait_budget_names_steps_and_preserves_requested_stimulus(self):
        first = self.gate | {"timeout_ms": 80000}
        second = first | {"id": "end"}
        with self.assertRaisesRegex(ValueError, "161620ms.*11620ms.*end.timeout_ms=68380.*seen.timeout_ms=68380"):
            self.compile([self.press, first, second, self.sample])
        self.assertEqual(first["timeout_ms"], 80000)
        self.compile([self.press, first, second | {"timeout_ms": 68380}, self.sample])

    def test_quiet_after_boot_only_warns_for_blocking_baseline(self):
        for refs in (["seen", "log"], ["seen"]):
            steps = [self.gate, self.sample, self.press]
            actions, labels, ex = self.compile(steps, stimulus=None, evidence=refs)
            spec = execution_spec(self.context, {"steps": steps, "labels": labels}, actions, ex)
            notes = timing_notes(timeline(actions, labels, spec), ex, spec)
            self.assertEqual(any("阻断 tap" in n and "seen" in n for n in notes), "log" in refs)

    def test_gate_preview_tracks_expanded_controls_without_rewriting_actions(self):
        level = dict(id="level", op="set", channel="dial.x", value=.5)
        pulse = dict(id="pulse", op="pulse", channel="dial.x", value=-1, restore=0, duration_ms=400)
        steps = [self.gate, level, level | {"id":"same"}, self.gate | {"id":"first"},
                 self.press, pulse, self.gate | {"id":"last"}]
        actions, labels, ex = compile_experiment(self.context, steps, [], continuous=True)
        spec = execution_spec(self.context, {"steps": steps, "labels": labels}, actions, ex)
        rows = timeline(actions, labels, spec)["actions"]
        self.assertEqual(rows[0]["held_controls"], {})
        self.assertEqual(rows[3]["held_controls"], {"dial.x": {"value":.5, "step":"level", "from_index":1}})
        expected = {"dial.x": {"value":0, "step":"pulse", "from_index":len(actions)-2},
                    "key.pressed": {"value":0, "step":"tap", "from_index":6}}
        self.assertEqual(rows[-1]["held_controls"], expected)
        self.assertNotIn("held_controls", str(actions))
        self.assertNotIn("held_controls", str(timeline(actions, labels)))
        restart = {"operation":"wokwi_restart_simulation", "arguments":{}}
        resumed = timeline(actions + [restart, actions[0]], labels + ["restart", "again"], spec)
        self.assertEqual(resumed["actions"][-1]["held_controls"], {})

    def test_interval_preview_distinguishes_interruption_from_natural_completion(self):
        level = dict(id="level", op="set", channel="dial.x", value=.5)
        steps = [self.press, level, level | {"id":"repeat"}, self.gate, self.sample,
                 level | {"id":"after", "value":0}]
        def scope(seq, refs, fixed=False):
            check = dict(behavior_id="B1", stimulus="tap", evidence=refs, comparison="compare", fixed_window=fixed)
            actions, labels, ex = compile_experiment(self.context, seq, [check], continuous=True)
            plan = dict(named=dict(steps=seq, checks=[check]), timeline=timeline(actions, labels),
                        behavior_snapshot={"B1":{"firmware_interval":["begin","edge"]}})
            return interval_scope(plan, ex[0])
        # Remove the inline sample before a later input: foreground reads cannot delay inputs.
        seq = steps[:4] + steps[5:]
        s = scope(seq, ["seen"])
        self.assertEqual(s["later_inputs"], ["level"])
        self.assertIn("seen 前还会施加 level", interval_notes({"B1":s})[0])
        clean = scope([self.press, self.gate, level], ["seen"])
        self.assertFalse(interval_notes({"B1":clean}))
        interrupted = scope(steps[:3] + [self.sample], ["log"], True)
        self.assertIsNone(interrupted["endpoint_wait"])
        self.assertEqual(interrupted["later_inputs"], ["level"])
        self.assertIn("中断对照", interval_notes({"B1":interrupted})[0])
        self.assertFalse(scope([self.press, self.gate, level], ["seen"], True)["later_inputs"])

    def test_immediate_serial_snapshot_warns_before_first_input_only(self):
        snap = dict(id="snap", op="snapshot", channel="serial")
        for prefix in ([], [self.gate], [dict(id="delay", op="delay", duration_ms=500)]):
            steps = prefix + [snap, self.press]
            actions, labels, ex = compile_experiment(self.context, steps, [], continuous=True)
            spec = execution_spec(self.context, {"steps": steps, "labels": labels}, actions, ex)
            notes = timing_notes(timeline(actions, labels, spec), ex, spec)
            self.assertEqual(any("空读会阻断 tap" in n for n in notes), not prefix)

    def test_prior_stimulus_may_consume_gate_but_is_not_forbidden(self):
        short = dict(id="probe", op="pulse", channel="dial.x", value=.8, restore=0, duration_ms=100)
        for value in (.8, -.8):
            held = dict(id="hold", op="set", channel="dial.x", value=value)
            actions, labels, ex = self.compile([short, held, self.gate], stimulus="hold", evidence=["seen"])
            notes = timing_notes(timeline(actions, labels), ex)
            self.assertEqual(any("probe" in n and "hold" in n and "seen" in n for n in notes), value == .8)

    def test_warn_only_when_auxiliary_window_is_required_with_trace(self):
        probe = self.sample | {"id": "extra", "after": "seen"}
        for required in (["seen", "extra"], ["log", "extra"], ["seen", "log"], ["extra"]):
            check = dict(behavior_id="B1", stimulus="tap", evidence=required, comparison="compare")
            actions, labels, ex = compile_experiment(self.context, [self.press, self.gate, self.sample],
                                                     [check], [probe], continuous=True)
            notes = timing_notes(timeline(actions, labels), ex)
            self.assertEqual(any("局部串口窗口 extra" in n for n in notes), len(required) > 1 and "extra" in required)

    def test_event_roles_use_declared_ids_only_and_do_not_change_mcp(self):
        steps = [self.press, self.gate, self.sample]
        actions, labels, ex = self.compile(steps)
        named = dict(steps=steps, labels=labels, event_roles={"edge":"input_ack"})
        spec = execution_spec(self.context, named, actions, ex)
        self.assertEqual(spec["event_roles"], {"edge":"input_ack"})
        self.assertNotIn("event_roles", str(actions))
        for invalid in [{"unknown":"sample"}, {"edge":"guess"}]:
            with self.assertRaisesRegex(ValueError, "event_roles"):
                execution_spec(self.context, named | {"event_roles": invalid}, actions, ex)

    def test_interval_preflight_surfaces_missing_periodic_events_on_same_clock(self):
        events = {k: {"clock_prefix": "ms="} for k in ("a", "b", "tick")}
        events.update(boot={}, other={"clock_prefix": "different="})
        pair = [{"firmware_interval": ["a", "b"]}]
        roles = {"a": "transition", "b": "completion"}
        with self.assertRaisesRegex(ValueError, r"\['tick'\]"):
            check_interval_roles(events, roles, pair)
        for kind in ("sample", "unknown"):
            check_interval_roles(events, roles | {"tick": kind}, pair)
        check_interval_roles(events, {}, [{"firmware_interval": ["?", "b"]}])
        check_interval_roles(events, {}, [{}])

    def test_timing_plan_needs_bound_endpoint_after_stimulus_unless_bounded(self):
        events = {k: {"clock_prefix": "ms="} for k in ("begin", "edge", "tick")}
        roles = {"begin": "transition", "edge": "completion", "tick": "sample"}
        behaviors = {"B1": {"firmware_interval": ["begin", "edge"]}}
        check = dict(behavior_id="B1", stimulus="tap", evidence=["seen", "log"])
        steps = [self.press, self.gate, self.sample]
        check_interval_plan(steps, [check], behaviors, events, roles)
        for seq, item in [(steps, check | {"evidence": ["log"]}),
                          ([self.gate, self.press, self.sample], check),
                          ([self.press, self.sample], check | {"evidence": ["log"]})]:
            with self.assertRaisesRegex(ValueError, "wait_event"):
                check_interval_plan(seq, [item], behaviors, events, roles)
            check_interval_plan(seq, [item | {"fixed_window": True}], behaviors, events, roles)
        with self.assertRaisesRegex(ValueError, "event_roles.*wait_event"):
            check_interval_plan([self.press], [check], behaviors, events, {})
        check_interval_plan([self.press], [check], {"B1": {"firmware_interval": ["?", "edge"]}}, events, {})
        for clock in ({}, {"clock_prefix": "other="}):
            check_interval_plan([self.press], [check], behaviors, events | {"edge": clock}, {})

    def test_named_indices_and_rejections(self):
        steps = [self.press, self.gate, self.sample]
        actions, _, ex = self.compile(steps, evidence=["seen", "log"])
        self.assertEqual(ex[0]["read_indices"], [3, 4])
        self.assertEqual(actions[3]["arguments"]["contains"], "[edge]")
        for invalid in [steps + [self.sample], [self.press, self.gate | {"event": "fake"}, self.sample],
                        [self.sample, self.press], [self.press, self.sample | {"since": "future"}],
                        [self.press, dict(id="log", op="snapshot", channel="vcd")]]:
            with self.assertRaises(ValueError):
                self.compile(invalid)
        for refs in [["tap"], ["unknown"], ["log", "log"]]:
            with self.assertRaises(ValueError):
                self.compile(steps, evidence=refs)

    def test_timeline_expansion_and_conditional_bounds(self):
        actions, labels, _ = self.compile([self.gate, self.press, self.sample])
        preview = timeline(actions, labels)
        self.assertEqual(preview["actions"][-1]["start_wait_ms"], [120, 5120])
        self.assertEqual(preview["total_wait_ms"], [1620, 6620])
        self.assertEqual(labels, ["seen", "tap", "tap", "tap", "log"])

    def test_independent_binding_errors_return_in_one_batch(self):
        checks = [dict(behavior_id="B1", evidence=["log"], comparison="response"),
                  dict(behavior_id="B2", stimulus="tap", evidence=["missing"], comparison="delay"),
                  dict(behavior_id="B3", stimulus="tap", evidence=["log"], comparison="valid")]
        with self.assertRaises(ValueError) as caught:
            compile_experiment(self.context, [self.press, self.sample], checks)
        self.assertEqual([msg.split(":")[0] for msg in caught.exception.issues], ["B1", "B2"])

    def test_background_requires_anchor_continuous_session_and_read_only(self):
        anchor = dict(operation="wait", arguments={"milliseconds": 100})
        sample = dict(operation="sample_serial", offset_ms=0, arguments={"duration_ms": 500})
        clear = dict(operation="wokwi_read_serial", arguments={"clear": True})
        for actions in ([sample], [anchor, sample, clear], [anchor, sample, dict(operation="wokwi_restart_simulation")],
                        [anchor, clear | {"offset_ms": 10}], [anchor, anchor | {"offset_ms": 20}],
                        [anchor, sample | {"offset_ms": 90000, "arguments": {"duration_ms": 70000}}]):
            with self.subTest(actions=actions), self.assertRaises(ValueError):
                InspectSimulationInput(expected_version=2, actions=actions)

    def test_preserve_earlier_scope_across_inputs_and_snapshot(self):
        steps = [self.press, dict(id="move", op="set", channel="dial.x", value=1),
                 dict(id="now", op="snapshot", channel="serial"), self.sample | {"since": "tap"}]
        actions, _, _ = self.compile(steps)
        self.assertEqual(actions[-1]["arguments"]["since_action"], 0)
        self.assertFalse(actions[-2]["arguments"]["clear"])

    def test_background_anchors_hold_duration_and_binding(self):
        steps = [self.gate, self.press, self.press | {"id": "again"}]
        reads = [self.sample | {"after": "tap"}, dict(id="shot", op="snapshot", after="tap",
                 part_id="display", offset_ms=80)]
        checks = [dict(behavior_id="B1", stimulus="tap", evidence=["log", "shot"], comparison="response")]
        actions, labels, exp = compile_experiment(self.context, steps, checks, reads)
        view = timeline(actions, labels)
        self.assertEqual(view["hold_ranges_ms"], [[120,120], [0,0], [120,120]])
        self.assertEqual(view["foreground_wait_ms"], [240, 5240])
        self.assertEqual(view["total_wait_ms"], [1500, 6500])
        self.assertEqual(view["actions"][3]["start_wait_ms"], [80,5080])
        self.assertNotIn("next_input", view["actions"][3])
        self.assertEqual(view["actions"][2]["next_input"]["relative_ms"], [120,120])
        self.assertEqual(view["actions"][2]["next_input"]["risk"], "may_span_change")
        self.assertEqual(actions[2]["arguments"]["since_action"], 1)
        self.assertEqual(exp[0]["read_indices"], [2,3])
        for invalid in [{"after":"missing"}, {"after":"shot"}, {"id":"tap"}, {"duration_ms":3},
                        {"channel":"serial"}, {"offset_ms":-1}]:
            with self.assertRaises(ValueError):
                compile_experiment(self.context, steps, checks, [reads[0], reads[1] | invalid])

    def test_hold_does_not_restart_for_identical_input_or_include_prior_gate(self):
        down = dict(id="down", op="set", channel="key.pressed", value=1)
        steps = [self.gate, down, dict(id="wait", op="delay", duration_ms=1400), down | {"id":"repeat"},
                 self.sample | {"duration_ms":300}, self.gate | {"id":"during"}, down | {"id":"up","value":0}]
        with self.assertRaisesRegex(ValueError, r"log \(\+300ms\)"):
            self.compile(steps, stimulus="down")
        # Legacy sequential batches still report all elapsed time.
        actions, labels, _ = self.compile(steps[:-1], stimulus="down")
        actions.append(dict(operation="wokwi_set_control", arguments=dict(partId="key", control="pressed", value=0)))
        labels.append("up")
        view = timeline(actions, labels)
        self.assertEqual(view["hold_ranges_ms"], [[1700,6700]])
        self.assertTrue(view["actions"][3]["repeated_value"])
        self.assertIsNone(view["holds"][-1]["range_ms"])

    def test_between_input_sampling_must_not_hide_control_time(self):
        start = dict(id="start", op="set", channel="dial.x", value=1)
        end = start | {"id":"end", "value":0}
        delay = dict(id="hold", op="delay", duration_ms=230)
        read = self.sample | {"duration_ms":400}
        with self.assertRaisesRegex(ValueError, "observations"):
            self.compile([start, delay, read, end], stimulus="start")
        checks = [dict(behavior_id="B1", stimulus="start", evidence=["log"], comparison="state change")]
        actions, labels, _ = compile_experiment(self.context, [start, delay, end], checks, [read | {"after":"start"}])
        self.assertEqual(timeline(actions, labels)["hold_ranges_ms"], [[230, 230]])
        self.compile([read | {"id":"baseline"}, start, end, read | {"since":"start"}], stimulus="start")

    def test_delayed_baseline_and_tied_reads(self):
        steps = [dict(id="begin",op="delay",duration_ms=600), self.press]
        baseline = dict(id="log",op="snapshot",after="begin",offset_ms=0,channel="serial")
        checks = [dict(behavior_id="B1", evidence=["log"],comparison="initial value")]
        with self.assertRaisesRegex(ValueError, "baseline"):
            compile_experiment(self.context, steps, checks, [baseline])
        steps.insert(1, dict(id="before",op="delay",duration_ms=50))
        actions, labels, _ = compile_experiment(self.context, steps, checks, [baseline])
        self.assertNotIn("next_input", timeline(actions,labels)["actions"][1])
        checks[0]["stimulus"] = "tap"
        actions, labels, _ = compile_experiment(self.context, steps, checks, [baseline | {"after":"tap","offset_ms":120}])
        self.assertEqual(timeline(actions, labels)["actions"][3]["next_input"]["risk"], "starts_at_or_after_change")

    def test_v2_barrier_exit_and_release_are_host_owned(self):
        self.context["capabilities"]["observability"]["events"]["exit"] = {"contains": "[exit]"}
        steps = [self.gate | {"until_event":"exit"}, self.press]
        reads = [dict(id="base", after="seen", op="snapshot", part_id="screen", offset_ms=40)]
        checks = [dict(behavior_id="B1", evidence=["base"], comparison="initial")]
        actions, labels, ex = compile_experiment(self.context, steps, checks, reads, continuous=True)
        spec = execution_spec(self.context, {"steps":steps,"labels":labels}, actions, ex)
        view = timeline(actions, labels, spec)
        self.assertEqual(spec["restores"], {"2":4})
        self.assertEqual(spec["guards"], {"0":"exit"})
        self.assertNotIn("until_event", actions[0]["arguments"])
        self.assertEqual(view["actions"][1]["required_before_input"], "tap")
        self.assertEqual(view["actions"][2]["start_wait_ms"], [40,5040])
        self.assertEqual(view["total_wait_ms"], [160,5160])
        for invalid in ["edge", "missing"]:
            with self.assertRaisesRegex(ValueError, "until_event"):
                compile_experiment(self.context, [self.gate | {"until_event":invalid}, self.press],
                                   checks, reads, continuous=True)

    def test_preview_distinguishes_open_hold_repeat_and_input_race(self):
        key = dict(id="down", op="set", channel="key.pressed", value=1, duration_ms=100)
        steps = [self.gate, key, key | {"id":"again"}]
        reads = [dict(id="shot", after="down", offset_ms=120, op="snapshot", part_id="p")]
        actions, labels, ex = compile_experiment(self.context, steps, [], reads, continuous=True)
        spec = execution_spec(self.context, {"steps":steps, "labels":labels}, actions, ex)
        notes = timing_notes(timeline(actions, labels, spec))
        for expected in ("seen 在第一次输入前", "shot 可能碰到或跨过 again", "again 重发", "down 将一直保持"):
            self.assertTrue(any(expected in note for note in notes), notes)
        actions, labels, _ = compile_experiment(self.context, [self.press], [], continuous=True)
        self.assertEqual(timing_notes(timeline(actions, labels)), [])

    def test_same_capture_slot_is_not_a_temporal_comparison(self):
        first = dict(id="before", during="tap", op="snapshot", part_id="p")
        for other, expected in ((first, True), (first | {"part_id":"q"}, False),
                                (dict(op="snapshot", after="tap", offset_ms=80, part_id="p"), False)):
            reads = [first, other | {"id":"later"}]
            actions, labels, _ = compile_experiment(self.context, [self.press], [], reads, continuous=True)
            notes = timing_notes(timeline(actions, labels))
            self.assertEqual(any("同一时刻" in n for n in notes), expected, notes)

    def test_preview_reports_only_the_binding_missing_early_serial(self):
        steps = [self.press, self.press | {"id":"next"}, self.sample]
        checks = [dict(behavior_id=bid, stimulus=step, evidence=["log"], comparison="changes")
                  for bid, step in (("B1", "tap"), ("B2", "next"))]
        for sample, expected in ((self.sample, 1), (self.sample | {"since":"tap"}, 0)):
            actions, labels, ex = compile_experiment(self.context, steps[:-1]+[sample], checks, continuous=True)
            notes = timing_notes(timeline(actions, labels), ex)
            self.assertEqual(len(notes), expected)
            if expected:
                self.assertIn("B1: log 从 next", notes[0])
                self.assertIn("since=tap", notes[0])

    def test_preview_distinguishes_recovery_from_a_new_stimulus(self):
        reads = [dict(id="read", op="snapshot", part_id="p", after="tap", offset_ms=300)]
        actions, labels, _ = compile_experiment(self.context, [self.press], [], reads, continuous=True)
        self.assertIn("从恢复时或恢复后开始", timing_notes(timeline(actions, labels))[0])

    def test_during_delay_and_after_delay_have_distinct_anchors(self):
        steps = [dict(id="gap", op="delay", duration_ms=12000), self.press]
        reads = [dict(id="late", after="gap", op="snapshot", part_id="p"),
                 dict(id="mid", during="gap", op="snapshot", part_id="p"),
                 dict(id="log", during="gap", op="observe", duration_ms=4000)]
        actions, labels, ex = compile_experiment(self.context, steps, [], reads, continuous=True)
        spec = execution_spec(self.context, {"steps":steps, "labels":labels}, actions, ex)
        view = timeline(actions, labels, spec)
        self.assertEqual([view["actions"][labels.index(read)]["start_wait_ms"][0]
                          for read in ("mid", "log", "late", "tap")], [6000, 4000, 12000, 12000])
        self.assertEqual(view["total_wait_ms"], [12120, 12120])
