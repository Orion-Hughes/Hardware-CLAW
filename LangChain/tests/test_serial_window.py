import unittest
from hardware_claw.adapters.serial_window import SerialCursor, SerialScopes, observe, window_summary
from hardware_claw.contracts.simulation_mcp import InspectSimulationInput


class WindowTests(unittest.IsolatedAsyncioTestCase):
    async def test_anchored_capture_survives_release_without_replaying_gate(self):
        stimulus = {"operation": "wokwi_write_serial", "arguments": {"text": "x"}}
        args = dict(since_action=0, timeout_ms=100, contains="[edge]")
        gate = {"operation": "wait_serial", "arguments": args}
        actions = InspectSimulationInput(expected_version=1, actions=[stimulus, stimulus, gate]).actions
        scopes = SerialScopes(actions)
        scopes.mark_input(0, "old [edge]\n")
        scopes.mark_input(1, "old [edge]\n[edge]\n")
        snapshots = ["old [edge]\n[edge]\nreleased\n"] * 3
        cursor = scopes.cursor("wait_serial", args)
        self.assertEqual((await self.run_window(cursor, snapshots, **args))["outcome"], "triggered")
        self.assertEqual((await self.run_window(cursor, snapshots, **args))["outcome"], "not_triggered")
        r = await self.run_window(scopes.cursor("sample_serial", args), snapshots, "sample_serial",
                                  duration_ms=100, since_action=0)
        self.assertEqual([s["line"] for s in r["samples"]], ["[edge]", "released"])
        for invalid in [[gate], [stimulus, {"operation": "wokwi_restart_simulation"}, gate],
                        [stimulus, {"operation": "wokwi_read_serial", "arguments": {"clear": True}}, gate]]:
            with self.assertRaisesRegex(ValueError, "since_action"):
                InspectSimulationInput(expected_version=1, actions=invalid)

    def test_cursor_watermark_fragments_and_reset(self):
        c = SerialCursor()
        c.mark("OLD\npart")
        self.assertEqual(c.take("OLD\npart end\nA\r"), [])
        self.assertEqual(c.take("OLD\npart end\nA\r\n"), ["A"])
        self.assertEqual(c.take(c.previous), [])
        with self.assertRaisesRegex(ValueError, "gap"):
            c.take("new ring\n")

    async def run_window(self,c, snapshots, op="wait_serial", **args):
        t, reads = [12.], iter(snapshots)
        async def read():
            return next(reads)
        async def sleep(n):
            t[0] += n
        return await observe(c,read,op,args,clock=lambda:t[0],sleep=sleep)

    async def test_two_triggers_one_poll_then_new_stimulus(self):
        c=SerialCursor()
        for s,n in [("alpha",105),("beta",106)]:
            r=await self.run_window(c,["t=105 alpha\nt=106 beta\n"],contains=s,timeout_ms=800,clock_prefix="t=")
            self.assertEqual(r["samples"][r["match_index"]]["firmware_ms"],n)
        c.mark(c.previous)
        r=await self.run_window(c,[c.previous]*4,contains="beta",timeout_ms=1000)
        self.assertEqual((r["outcome"], r["samples"]),("not_triggered",[]))

    async def test_sample_only_new_lines_and_flag_truncation(self):
        r=await self.run_window(SerialCursor(),["old\n","old\nnew\n","old\nnew\n"],"sample_serial",duration_ms=1000)
        self.assertEqual([s["line"] for s in r["samples"]],["new"])
        self.assertEqual(r["last_read_offset_ms"],850)
        r=await self.run_window(SerialCursor(),["old\n","replacement\n"],contains="replacement",timeout_ms=900)
        self.assertEqual(r["outcome"],"serial_history_gap")

    async def test_event_time_never_borrows_a_counter_or_nearby_timestamp(self):
        for line, expected in [("clock=0 done elapsed=345", 0), ("done elapsed=345", None)]:
            args = dict(contains="done", timeout_ms=1000, clock_prefix="clock=")
            r = await self.run_window(SerialCursor(), ["clock=123 previous\n" + line + "\n"], **args)
            summary = window_summary(r, args)
            self.assertEqual(summary["matched_event_firmware_ms"], expected)
            self.assertEqual("timing_gap" in summary, expected is None)
        r = await self.run_window(SerialCursor(), ["clock=123 previous\n"]*4, **args)
        self.assertIsNone(window_summary(r, args)["matched_event_firmware_ms"])

    async def test_shorter_than_poll_period_has_a_second_read(self):
        r=await self.run_window(SerialCursor(),["","end\n"],"sample_serial",duration_ms=100)
        self.assertEqual([s["line"] for s in r["samples"]],["end"])

    def test_window_contract(self):
        for acts in [[{"operation":"wait_serial","arguments":{"timeout_ms":1}}],
                     [{"operation":"wait_serial","arguments":{"timeout_ms":1,"contains":"x\ny"}}],
                     [{"operation":"sample_serial","arguments":{"duration_ms":90000}}]*2]:
            with self.assertRaises(ValueError):
                InspectSimulationInput(expected_version=0,actions=acts)

    def test_wait_budget_reports_actual_excess_and_accepts_boundary(self):
        actions = [{"operation": "wait_serial", "arguments": {"timeout_ms": 35000, "contains": "event"}}]*2 + [
            {"operation": "sample_serial", "arguments": {"duration_ms": 80000}}]
        InspectSimulationInput(expected_version=0, actions=actions)
        with self.assertRaisesRegex(ValueError, r"151500ms.*1500ms.*78500ms for actions\[2\]"):
            InspectSimulationInput(expected_version=0, actions=actions + [
                {"operation": "wait", "arguments": {"milliseconds": 1500}}])
        with self.assertRaisesRegex(ValueError, "70000ms.*10000ms.*160000ms.*10000ms"):
            InspectSimulationInput(expected_version=0, actions=[
                {"operation": "wait", "arguments": {"milliseconds": 10000}}]*7 + [
                {"operation": "sample_serial", "arguments": {"duration_ms": 90000}}])
