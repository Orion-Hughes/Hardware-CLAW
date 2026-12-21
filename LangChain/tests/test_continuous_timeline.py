"""Offline cumulative UART and scheduling checks. No simulator or credentials."""
import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path

from hardware_claw.adapters.continuous_timeline import ContinuousTimeline
from hardware_claw.projects.service import ROOT


class TimelineTests(unittest.IsolatedAsyncioTestCase):
    def stream(self, read=None, **opts):
        spec = {"labels":["stim","gate","next","sample"],
                "events":{"entry":{"contains":"[on]", "clock_prefix":"t="},
                          "exit":{"contains":"[off]"}}, "guards":{"1":"exit"}}
        return ContinuousTimeline(spec, read, time.monotonic(), interval=10, **opts)

    async def test_partial_before_input_cannot_trigger_and_samples_do_not_consume_gate(self):
        text = "old\n[o"
        async def read():
            return text
        stream = self.stream(read)
        await stream.refresh()
        self.assertIsNone(stream.before_input(0))
        text += "n] t=1\n[on] t=2\n[on] t=2\n"
        await stream.refresh()
        args = dict(since_action=0, contains="[on]", timeout_ms=500, clock_prefix="t=")
        first, second, sample = await asyncio.gather(
            stream.window(1, "wait_serial", args), stream.window(2, "wait_serial", args),
            stream.window(3, "sample_serial", dict(since_action=0, duration_ms=180)))
        await stream.close(1)
        self.assertEqual(sample["outcome"], "window_complete")
        self.assertEqual([row["seq"] for row in sample["samples"]], [3,4])
        self.assertEqual([gate["samples"][0]["seq"] for gate in (first, second)], [3,4])
        self.assertEqual(first["samples"][0]["firmware_ms"], 2)
        self.assertIsNone(stream.before_input(2))

    async def test_reset_breaks_cross_gap_matching_and_preserves_tail(self):
        stream = self.stream()
        stream.ingest("old\npart", 0)
        stream.before_input(0)
        stream.ingest("new\n[on]", 10)
        stream.ingest("new\n[on]\nnext\npartial", 20)
        result = await stream.window(1, "wait_serial", dict(since_action=0, contains="[on]", timeout_ms=1))
        self.assertEqual(result["outcome"], "serial_history_gap")
        self.assertEqual([r["line"] for r in stream.lines], ["old","next"])
        await stream.close(1)
        self.assertEqual(stream.rows[-1]["text"], "partial")

    async def test_inflight_read_is_not_a_fresh_boundary(self):
        started, release = [asyncio.Event() for _ in range(2)], [asyncio.Event() for _ in range(2)]
        active = peak = calls = 0
        async def read():
            nonlocal active, peak, calls
            idx = calls
            calls += 1
            active += 1
            peak = max(peak, active)
            if idx < 2:
                started[idx].set()
                await release[idx].wait()
            active -= 1
            return "prior\n" + ("fresh\n" if idx else "")
        stream = self.stream(read)
        first = asyncio.create_task(stream.refresh())
        await asyncio.wait_for(started[0].wait(), 1)
        other = asyncio.gather(stream.refresh(), stream.refresh())
        await asyncio.sleep(0)
        release[0].set()
        await asyncio.wait_for(started[1].wait(), 1)
        await first
        self.assertFalse(other.done())
        release[1].set()
        await asyncio.wait_for(other, 1)
        self.assertEqual((calls, peak, stream.polls), (2,1,2))
        self.assertEqual(stream.lines[-1]["line"], "fresh")
        await stream.close(1)

    async def test_cancelled_reader_wakes_waiters(self):
        async def read():
            raise asyncio.CancelledError()
        stream = self.stream(read)
        await asyncio.wait_for(stream.refresh(), 1)
        self.assertEqual(stream.before_input(0), "serial_read_cancelled")
        await stream.close(1)

    async def test_missing_final_poll_is_not_a_complete_window(self):
        async def read():
            if stream.polls:
                await asyncio.Event().wait()
            return "prior\n"
        stream = self.stream(read)
        await stream.refresh()
        stream.before_input(0)
        result = await stream.window(3, "sample_serial", dict(since_action=0, duration_ms=60))
        self.assertEqual(result["outcome"], "read_timeout")
        await stream.close(.02)
        self.assertEqual(stream.gaps[-1]["reason"], "final_read_timeout")

    async def test_missing_event_with_responsive_reader_is_not_triggered(self):
        async def read():
            return "[on] t=10\n"
        stream = self.stream(read)
        await stream.refresh()
        stream.before_input(0)
        result = await stream.window(1, "wait_serial", dict(since_action=0, contains="[on]", timeout_ms=200))
        await stream.close(1)
        self.assertEqual(result["outcome"], "not_triggered")
        self.assertFalse(result["samples"])

    def test_export_offsets_use_redacted_characters_and_report_loss(self):
        stream = self.stream()
        stream.ingest("开机 SECRET\n[on] t=4\n[on] t=9\n", 1)
        stream.log("input_sent", 0, arguments={"value":1})
        (ROOT/"temp").mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=ROOT/"temp") as folder:
            view = stream.export(Path(folder), "SECRET", 10000)
            text = (Path(folder)/view["filename"]).read_text("utf8")
            self.assertNotIn("SECRET", text)
            self.assertEqual(json.JSONDecoder().raw_decode(text, view["step_offsets"]["stim"])[0]["seq"], 4)
            event = view["events"]["entry"]
            self.assertEqual(event["count"], 2)
            self.assertEqual(event["last"]["firmware_ms"], 9)
            self.assertEqual(json.JSONDecoder().raw_decode(text, event["first"]["offset"])[0]["seq"], 2)
            partial = stream.export(Path(folder), "SECRET", 220)
            self.assertTrue(partial["truncated"])
            self.assertIn("evidence_limit", partial["gaps"])
            self.assertEqual(partial["inputs"], [])
            self.assertNotIn("filename", stream.export(Path(folder), "SECRET", 0))

    def test_memory_bound_stops_further_input(self):
        stream = self.stream(capacity=100)
        stream.ingest("x"*200 + "\n", 0)
        self.assertEqual(stream.before_input(0), "timeline_limit")
        self.assertEqual(len(stream.gaps), 1)
