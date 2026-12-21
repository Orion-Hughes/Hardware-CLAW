"""One cumulative UART reader per named session. Consumers never clear the buffer."""
import asyncio
import json
import re
import time

from .serial_window import SerialCursor


class ContinuousTimeline:
    def __init__(self, spec, read, started, *, clock=time.monotonic, interval=.5, capacity=2_000_000):
        self.spec, self.read, self.started = spec, read, started
        self.clock, self.interval, self.capacity = clock, interval, capacity
        self.rows, self.lines, self.gaps = [], [], []
        self.marks, self.consumed, self.guards = {}, {}, []
        self.cursor = SerialCursor()
        self.wake, self.changed = asyncio.Event(), asyncio.Event()
        self.started_polls = self.polls = self.size = 0
        self.task = self.error = None
        self.closing = False
        self.last_receipt = None

    def ms(self):
        return round((self.clock() - self.started) * 1000)

    def log(self, kind, index=None, **fields):
        row = {"seq":len(self.rows)+1, "host_ms":self.ms(), "kind":kind, **fields}
        if index is not None:
            row.update(action=index, step=self.spec["labels"][index])
        self.size += len(json.dumps(row, ensure_ascii=False).encode()) + 2
        if self.size > self.capacity:
            if self.error != "timeline_limit":
                self.error = "timeline_limit"
                row = {"seq":len(self.rows)+1, "host_ms":self.ms(), "kind":"gap", "reason":self.error}
                self.rows.append(row)
                self.gaps.append(row)
            return None
        self.rows.append(row)
        if kind == "gap":
            self.gaps.append(row)
        return row

    def ingest(self, snapshot, sent):
        self.polls += 1
        self.last_receipt = self.clock()
        try:
            lines = self.cursor.take(snapshot)
        except ValueError:
            self.log("gap", reason="serial_history_gap", fragment=self.cursor.tail, buffer=snapshot)
            self.cursor.mark(snapshot)
            return
        if len(self.cursor.tail) > 64000:
            self.error = "incomplete_line_limit"
            self.log("gap", reason=self.error)
            return
        for line in lines:
            events = [key for key, event in self.spec["events"].items() if event["contains"] in line]
            fields = {"line":line, "poll":self.polls, "sent_ms":sent, "events":events}
            if self.polls == 1:
                fields["origin"] = "initial_buffer"
            for key in events:
                prefix = self.spec["events"][key].get("clock_prefix")
                match = prefix and re.search(re.escape(prefix) + r"([0-9]{1,16})(?![0-9])", line)
                if match:
                    fields.setdefault("firmware_ms", {})[key] = int(match[1])
            row = self.log("serial", **fields)
            if not row:
                break
            self.lines.append(row)

    def notify(self):
        self.changed.set()
        self.changed = asyncio.Event()

    async def collect(self):
        try:
            while not self.error:
                self.wake.clear()
                sent = self.ms()
                self.started_polls += 1
                self.ingest(await self.read(), sent)
                self.notify()
                if self.error:
                    break
                try:
                    await asyncio.wait_for(self.wake.wait(), self.interval)
                except TimeoutError:
                    pass
        except asyncio.CancelledError:
            if not self.closing:
                self.error = "serial_read_cancelled"
                self.log("gap", reason=self.error)
            raise
        except Exception as exc:
            self.error = "serial_read_error"
            self.log("gap", reason=self.error, error=type(exc).__name__)
        finally:
            self.notify()

    async def refresh(self):
        # Wait for a poll *started* after the request, not an older in-flight RPC.
        if self.error:
            return
        if self.task is None:
            self.started_polls = self.polls
            self.task = asyncio.create_task(self.collect())
        target = self.started_polls + 1
        self.wake.set()
        while not self.error and not self.closing and self.polls < target:
            await self.changed.wait()

    async def close(self, timeout):
        if self.task:
            try:
                await asyncio.wait_for(self.refresh(), timeout)
            except TimeoutError:
                self.log("gap", reason="final_read_timeout")
            finally:
                self.closing = True
                self.task.cancel()
                await asyncio.gather(self.task, return_exceptions=True)
        if self.cursor.tail:
            self.log("fragment", text=self.cursor.tail)

    def mark(self):
        # A line already in progress cannot be attributed to a later stimulus.
        return (len(self.lines) + int(bool(self.cursor.tail) and not self.cursor.skip_fragment), len(self.gaps))

    def before_input(self, index):
        if self.error:
            return self.error
        for start, gap_count, event in self.guards:
            if gap_count != len(self.gaps):
                return "serial_history_gap"
            if any(event in row["events"] for row in self.lines[start:]):
                return "window_expired"
        self.guards.clear()
        self.marks[index] = self.mark()
        return None

    async def window(self, index, op, args):
        wait = op == "wait_serial"
        anchor = args.get("since_action")
        start, polls = self.clock(), self.polls
        deadline = start + args["timeout_ms" if wait else "duration_ms"] / 1000
        pos, gaps = self.marks[anchor] if anchor is not None else ((0, 0) if wait else self.mark())
        if wait:
            pos = max(pos, self.consumed.get(anchor, 0))
        rows, chars = [], 0
        prefix = args.get("clock_prefix")
        pattern = re.compile(re.escape(prefix) + r"([0-9]{1,16})(?![0-9])") if prefix else None

        def finish(outcome):
            return {"outcome":outcome, "samples":rows, "polls":self.polls-polls,
                    "host_elapsed_ms":round((self.clock()-start)*1000),
                    "last_read_offset_ms":round((self.last_receipt-start)*1000) if self.last_receipt is not None else None,
                    "time_basis":"host receipt; firmware_ms from declared log field only"}

        # Unanchored sampling needs a fresh boundary, not an old unread backlog.
        if not wait and anchor is None:
            try:
                await asyncio.wait_for(self.refresh(), max(0, deadline-self.clock()))
            except TimeoutError:
                return finish("read_timeout")
            pos, gaps = self.mark()
        tail_poll = None
        tail = deadline - min(.15, (deadline-start)*.2)
        while True:
            if self.error or gaps != len(self.gaps):
                return finish(self.error or "serial_history_gap")
            while pos < len(self.lines):
                rec = self.lines[pos]
                if rec["host_ms"] > round((deadline-self.started)*1000):
                    break
                pos += 1
                line = rec["line"]
                chars += len(line)
                if chars > 64000 or len(rows) >= 1024:
                    return finish("sample_limit")
                row = {"line":line, "seq":rec["seq"], "host_offset_ms":rec["host_ms"]-round((start-self.started)*1000)}
                stamp = pattern.search(line) if pattern else None
                if stamp:
                    row["firmware_ms"] = int(stamp[1])
                rows.append(row)
                if wait and args["contains"] in line:
                    self.consumed[anchor] = pos
                    exit_id = self.spec["guards"].get(str(index))
                    if exit_id:
                        self.guards.append((pos-1, gaps, exit_id))
                    return finish("triggered") | {"match_index":len(rows)-1}
            now = self.clock()
            if now >= deadline:
                if (tail_poll is None or self.polls < tail_poll or
                        self.last_receipt is None or self.last_receipt > deadline):
                    return finish("read_timeout")
                return finish("not_triggered" if wait else "window_complete")
            if tail_poll is None and now >= tail:
                tail_poll = self.started_polls + 1
                self.wake.set()
            if wait and self.polls == polls:
                self.wake.set()
            try:
                await asyncio.wait_for(self.changed.wait(), (deadline if tail_poll else tail)-now)
            except TimeoutError:
                pass

    def export(self, work, token, remaining):
        # Offsets are characters in the exact redacted file served by read_evidence.
        parts, offsets, chars, size = [], {}, 2, 4
        inputs, events = [], {}
        roles = self.spec.get("event_roles", {})
        edges, previous, last_clock, omitted = [], None, None, 0
        latest_send = None
        for row in self.rows:
            text = json.dumps(row, ensure_ascii=False).replace(token, "[REDACTED]")
            size += len(text.encode()) + 2
            if size > remaining:
                break
            if "step" in row:
                offsets.setdefault(row["step"], chars)
            if row["kind"] == "gap":
                previous = last_clock = None
                latest_send = None
            if row["kind"] in {"input_sent", "release_sent", "emergency_release_sent"}:
                # Receipt order only: pending UART output can arrive after an RPC.
                latest_send = {"seq":row["seq"], "step":row.get("step"), "kind":row["kind"]}
            if row["kind"] == "serial" and row["events"]:
                key = row["events"][0]
                stamp = row.get("firmware_ms", {}).get(key)
                prefix = self.spec["events"][key].get("clock_prefix")
                role = roles.get(key)
                if len(row["events"]) != 1 or stamp is None or not prefix or role in {None, "unknown"}:
                    previous = last_clock = None
                else:
                    if last_clock and (prefix != last_clock[0] or stamp < last_clock[1]):
                        previous = None
                    last_clock = (prefix, stamp)
                    if role != "sample":
                        edge = {"event":key, "seq":row["seq"], "firmware_ms":stamp, "offset":chars}
                        if latest_send:
                            edge["last_send_before_receipt"] = latest_send
                        if previous:
                            edge.update(from_seq=previous["seq"], delta_ms=stamp-previous["firmware_ms"])
                        if len(edges) < 48:
                            edges.append(edge)
                        else:
                            omitted += 1
                        previous = edge
            if row["kind"] in {"input_sent", "release_sent", "input_reply", "skipped",
                               "emergency_release_sent", "emergency_release_reply"}:
                inputs.append({k: row[k] for k in ("step", "action", "seq", "host_ms", "kind",
                                                    "is_error", "reason", "status") if k in row})
            for event in row.get("events", []):
                point = {"seq":row["seq"], "host_ms":row["host_ms"], "offset":chars}
                if event in row.get("firmware_ms", {}):
                    point["firmware_ms"] = row["firmware_ms"][event]
                entry = events.setdefault(event, {"first":point, "count":0})
                entry["count"] += 1
                if entry["count"] > 1:
                    entry["last"] = point
            parts.append(text)
            chars += len(text)+2
        summary = {"version":2, "polls":self.polls, "lines":len(self.lines),
                   "inputs":inputs, "events":events, "truncated":len(parts) != len(self.rows),
                   "gaps":[g["reason"] for g in self.gaps[:8]], "step_offsets":offsets,
                   "time_basis":"host_ms relative to session; firmware_ms independent"}
        if roles:
            summary.update(planner_event_roles=roles, firmware_edges=edges, omitted_edges=omitted)
        if len(parts) != len(self.rows):
            summary["gaps"].append("evidence_limit")
        if parts:
            (work/"timeline.json").write_bytes(("[\n"+",\n".join(parts)+"\n]").encode())
            summary.update(filename="timeline.json", rows=len(parts))
        return summary
