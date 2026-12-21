"""Host-side observation of the MCP cumulative UART buffer. No firmware-specific vocabulary."""
import asyncio
import re
import time


class SerialScopes:
    """Windows may include a whole pulse. Reading evidence never consumes a gate."""
    def __init__(self, actions):
        self.anchors = {a.arguments["since_action"] for a in actions if "since_action" in a.arguments}
        self.watermarks = self.anchors.copy()
        latest = None
        for i, action in enumerate(actions):
            if action.operation in {"wokwi_set_control", "wokwi_write_serial"}:
                latest = i
            elif action.operation in {"wokwi_restart_simulation", "wokwi_start_simulation"} or action.arguments.get("clear"):
                latest = None
            elif action.operation == "wait_serial" and "since_action" not in action.arguments and latest is not None:
                self.watermarks.add(latest)
        self.baselines = {}
        self.gates = {}
        self.latest = SerialCursor()

    def mark_input(self, index, snapshot):
        self.latest.mark(snapshot)
        if index in self.anchors:
            self.baselines[index] = snapshot
            self.gates[index] = SerialCursor()
            self.gates[index].mark(snapshot)

    def cursor(self, op, args):
        anchor = args.get("since_action")
        if anchor is None:
            return self.latest
        if op == "wait_serial":
            return self.gates[anchor]
        cursor = SerialCursor()
        cursor.mark(self.baselines[anchor])
        return cursor


class SerialCursor:
    def __init__(self):
        self.mark("")

    def mark(self, snapshot):
        self.previous = snapshot
        self.tail = ""
        self.pending = []
        self.skip_fragment = bool(snapshot and not snapshot.endswith("\n"))

    def take(self, snapshot):
        if not snapshot.startswith(self.previous):
            raise ValueError("serial_history_gap")
        new = snapshot[len(self.previous):]
        self.previous = snapshot
        parts = (self.tail + new).split("\n")
        self.tail = parts.pop()
        if self.skip_fragment and parts:
            parts.pop(0)
            self.skip_fragment = False
        return [line.rstrip("\r") for line in parts]


def window_summary(window, args):
    """Keep receipt time separate from the exact line that satisfied the event."""
    rows = window["samples"]
    summary = {"line_count": len(rows), "polls": window["polls"],
               "last_read_offset_ms": window["last_read_offset_ms"],
               "time_basis": "offsets and timeout: host; firmware_ms: declared log field only",
               "last_lines": [r["line"][:240] for r in rows[-3:]]}
    if rows and "seq" in rows[0]:
        # A successful named window returns every serial line between these rows.
        summary["serial_seq_range"] = [rows[0]["seq"], rows[-1]["seq"]]
    if "clock_prefix" in args:
        summary["clock_prefix"] = args["clock_prefix"]
        match = window.get("match_index")
        summary["matched_event_firmware_ms"] = rows[match].get("firmware_ms") if match is not None else None
        if "contains" in args and summary["matched_event_firmware_ms"] is None:
            summary["timing_gap"] = "No event timestamp. Other counters in last_lines cannot substitute for this endpoint."
    return summary


async def observe(cursor, read, operation, args, *, clock=time.monotonic, sleep=asyncio.sleep):
    wait = operation == "wait_serial"
    span = args["timeout_ms" if wait else "duration_ms"] / 1000
    interval = args.get("interval_ms", 500) / 1000
    start = clock()
    deadline = start + span
    final_poll = deadline - min(span * .15, interval * .3, .15)
    final_poll_taken = False
    rows, polls, chars = [], 0, 0
    last_read_ms = None
    pattern = re.compile(re.escape(args["clock_prefix"]) + r"([0-9]{1,16})(?![0-9])") if "clock_prefix" in args else None
    def result(reason):
        return {"outcome": reason, "polls": polls, "samples": rows,
                "host_elapsed_ms": round((clock() - start)*1000), "last_read_offset_ms": last_read_ms,
                "time_basis": "host receipt; firmware_ms only from declared serial field; no physical verdict"}
    while True:
        remaining = deadline - clock()
        if remaining <= 0:
            return result("not_triggered" if wait else "window_complete")
        if wait and cursor.pending:
            lines, cursor.pending = cursor.pending, []
            receipt = cursor.pending_receipt
        else:
            try:
                snapshot = await asyncio.wait_for(read(), timeout=remaining)
            except TimeoutError:
                return result("read_timeout")
            polls += 1
            receipt = clock()
            final_poll_taken |= receipt >= final_poll
            last_read_ms = round((receipt-start)*1000)
            if not wait and polls == 1 and "since_action" not in args:
                cursor.mark(snapshot)  # Start this sampling window at its own watermark.
                lines = []
            else:
                try:
                    lines = cursor.take(snapshot)
                except ValueError:
                    return result("serial_history_gap")
        for i, line in enumerate(lines):
            chars += len(line)
            if chars > 64000 or len(rows) >= 1024:
                return result("sample_limit")
            row = {"host_offset_ms": round((receipt-start)*1000), "line": line}
            stamp = pattern.search(line) if pattern else None
            if stamp:
                row["firmware_ms"] = int(stamp[1])
            rows.append(row)
            if wait and args["contains"] in line:
                cursor.pending = lines[i+1:]
                cursor.pending_receipt = receipt
                if sum(map(len, cursor.pending)) > 64000 or len(cursor.pending) > 1024:
                    return result("sample_limit")
                return result("triggered") | {"match_index": len(rows)-1}
        if wait and not polls:  # Unmatched leftover lines: check the backend without an extra sleep.
            continue
        left = deadline - clock()
        if left <= 0:
            continue
        now = clock()
        await sleep(min(interval, left, max(0, final_poll-now)) if not final_poll_taken else left)
