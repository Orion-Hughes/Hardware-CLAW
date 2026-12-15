"""Compile foreground controls/gates and independent read windows against one revision."""
import math

from ..contracts.simulation_mcp import InspectSimulationInput


class BindingErrors(ValueError):
    def __init__(self, issues):
        self.issues = issues
        super().__init__("; ".join(issues))


def validate_bindings(items, validate):
    """Report every independently invalid behavior before saving anything."""
    results, issues = [], []
    for item in items:
        try:
            results.append(validate(item))
        except ValueError as exc:
            issues.append(str(exc))
    if issues:
        raise BindingErrors(issues)
    return results


def compile_experiment(context, steps, checks, observations=None):
    io = context["io_map"]
    events = context["capabilities"].get("observability", {}).get("events", {})
    actions, labels, inputs, reads = [], [], {}, {}
    latest = None
    pending = {}
    ids = {step["id"] for step in steps}
    for read in observations or []:
        if read["id"] in ids:
            raise ValueError(f"duplicate observation ID: {read['id']}")
        ids.add(read["id"])
        during, after = read.get("during"), read.get("after")
        if bool(during) == bool(after) or (during and read.get("offset_ms", 0)):
            raise ValueError(f"{read['id']}: choose during=timed input OR after=step with optional offset_ms")
        pending.setdefault(during or after, []).append(read)

    def schedule():
        for read in pending.pop(name, []):
            offset = read.get("offset_ms", 0)
            target = read.get("channel")
            part = read.get("part_id")
            duration = read.get("duration_ms")
            if read.get("during"):
                hold = item.get("duration_ms")
                if name not in inputs or not hold:
                    raise ValueError(f"{read['id']}: during needs a set, press or pulse with duration_ms")
                width = duration or 0
                if width >= hold:
                    raise ValueError(f"{read['id']}: use a shorter read than {hold}ms or explicit after for a boundary")
                offset = (hold - width) // 2
            if read["op"] == "observe":
                if not duration or part or target not in (None, "serial"):
                    raise ValueError(f"{read['id']}: observe requires duration_ms and serial only")
                operation, args = "sample_serial", {"duration_ms": duration}
                if not offset and name in inputs:
                    args["since_action"] = inputs[name]
                clocks = {e.get("clock_prefix") for e in events.values()}
                if len(clocks) == 1 and None not in clocks:
                    args["clock_prefix"] = next(iter(clocks))
            elif duration or bool(target) == bool(part):
                raise ValueError(f"{read['id']}: snapshot requires exactly one channel or part_id, no duration")
            elif part:
                operation, args = "wokwi_take_screenshot", {"partId": part}
            else:
                binding = io["outputs"].get(target)
                if not binding:
                    raise ValueError(f"{read['id']}: select an output from {list(io['outputs'])}")
                operation, args = binding["operation"], dict(binding["arguments"])
                if target == "serial":
                    args["clear"] = False
            reads[read["id"]] = len(actions)
            labels.append(read["id"])
            actions.append({"operation": operation, "arguments": args, "offset_ms": offset})

    def emit(op, **args):
        labels.append(name)
        actions.append({"operation": op, "arguments": args})

    def delay(ms):
        while ms > 0:
            emit("wait", milliseconds=min(10000, ms))
            ms -= 10000

    def drive(value):
        binding = io["inputs"].get(channel)
        if not binding:
            raise ValueError(f"{name}: use an input from {list(io['inputs'])}")
        args = dict(binding["arguments"])
        if binding["action"] == "write":
            if op != "set" or not isinstance(value, str) or not value:
                raise ValueError(f"{name}: serial requires set with nonempty text")
            args["text"] = value
        else:
            bounds = binding.get("range")
            if (type(value) not in (float, int) or not math.isfinite(value)
                    or bounds and not bounds[0] <= value <= bounds[1]
                    or binding.get("type") == "int" and not float(value).is_integer()):
                raise ValueError(f"{name}: {channel} needs {binding.get('type')} within {bounds}")
            args["value"] = value
        emit(binding["operation"], **args)

    for item in steps:
        name, op = item["id"], item["op"]
        if name in labels:
            raise ValueError(f"duplicate step ID: {name}")
        fields = {k for k, v in item.items() if k not in {"id", "op"} and v is not None}
        required = {"set": {"channel", "value"}, "press": {"channel", "duration_ms"},
                    "pulse": {"channel", "value", "duration_ms", "restore"}, "delay": {"duration_ms"},
                    "wait_event": {"event", "timeout_ms"}, "observe": {"duration_ms"},
                    "snapshot": {"part_id"} if item.get("part_id") else {"channel"}}[op]
        optional = {"observe": {"since", "channel"}, "set": {"duration_ms"}}.get(op, set())
        if fields - optional != required:
            raise ValueError(f"{name}: {op} expects exactly {sorted(required)}" +
                             ("; optional since and channel=serial" if op == "observe" else ""))
        channel = item.get("channel")
        if op in {"set", "pulse", "press"}:
            latest = name
            inputs[name] = len(actions)
            if op == "press":
                control = io["inputs"].get(channel, {})
                if control.get("arguments", {}).get("control") != "pressed" or control.get("range") != [0, 1]:
                    raise ValueError(f"{name}: press requires a documented binary pressed channel")
            if op == "pulse" and item["value"] == item["restore"]:
                raise ValueError(f"{name}: pulse needs distinct value and restore")
            drive(1 if op == "press" else item["value"])
            schedule()
            if item.get("duration_ms"):
                delay(item["duration_ms"])
            if op != "set":
                drive(0 if op == "press" else item["restore"])
        elif op == "delay":
            delay(item["duration_ms"])
            schedule()
        else:
            reads[name] = len(actions)
            if op == "snapshot":
                if item.get("part_id"):
                    emit("wokwi_take_screenshot", partId=item["part_id"])
                else:
                    binding = io["outputs"].get(channel)
                    if not binding:
                        raise ValueError(f"{name}: select an output from {list(io['outputs'])}")
                    args = dict(binding["arguments"])
                    if channel == "serial":
                        args["clear"] = False
                    emit(binding["operation"], **args)
                continue
            start = item.get("since") or latest
            if start and start not in inputs:
                raise ValueError(f"{name}: since must be an earlier stimulus from {list(inputs)}")
            window = {"since_action": inputs[start]} if start else {}
            if op == "wait_event":
                event = events.get(item["event"])
                if not event:
                    raise ValueError(f"{name}: use an event ID from {list(events)} or observe without a gate")
                window.update({k: event[k] for k in ("contains", "clock_prefix") if k in event})
                emit("wait_serial", timeout_ms=item["timeout_ms"], **window)
                schedule()
            else:
                if channel not in (None, "serial"):
                    raise ValueError(f"{name}: observe captures serial; use snapshot for other outputs")
                clocks = {e.get("clock_prefix") for e in events.values()}
                if len(clocks) == 1 and None not in clocks:
                    window["clock_prefix"] = next(iter(clocks))
                emit("sample_serial", duration_ms=item["duration_ms"], **window)

    if pending:
        raise ValueError(f"observations.after must name set/press/pulse/delay/wait_event; during needs a timed input; invalid: {list(pending)}")
    InspectSimulationInput(expected_version=context["project_version"], actions=actions)
    # Inside a control sequence, input timing must be explicit. Preserve sequential
    # startup reads and trailing reads (including retrospective `since` scopes).
    controls = [i for i, a in enumerate(actions) if a["operation"] in {"wokwi_set_control", "wokwi_write_serial"}]
    if controls:
        blocking = [f"{labels[i]} (+{a['arguments']['duration_ms']}ms)"
                    for i, a in enumerate(actions) if controls[0] < i < controls[-1]
                    and a["operation"] == "sample_serial" and "offset_ms" not in a]
        if blocking:
            raise ValueError(f"Inline observe delays later inputs: {', '.join(blocking)}. "
                             "Move these reads to observations with after=input ID (omit since); "
                             "set the intended hold via delay, press or pulse. Use wait_event for a required gate.")
    preview = timeline(actions, labels)["actions"] if inputs and observations else None

    def compile_check(check):
        anchor, refs, bid = check.get("stimulus"), check["evidence"], check["behavior_id"]
        if anchor is not None and anchor not in inputs:
            raise ValueError(f"{bid}: stimulus must be one of {list(inputs)}")
        if set(refs) - reads.keys() or len(set(refs)) != len(refs):
            raise ValueError(f"{bid}: use unique evidence step IDs from {list(reads)}")
        indices = sorted(reads[r] for r in refs)
        if anchor is None and inputs and max(indices) >= min(inputs.values()):
            raise ValueError(f"{bid}: identify the causal stimulus from {list(inputs)}")
        if anchor is None and preview:
            first = min(inputs.values())
            if any(actions[i].get("offset_ms") is not None and
                   preview[i]["end_wait_ms"][0] >= preview[first]["start_wait_ms"][0] for i in indices):
                raise ValueError(f"{bid}: scheduled baseline may reach first input; add delay or use inline baseline")
        if anchor and max(indices) <= inputs[anchor]:
            raise ValueError(f"{bid}: evidence must include a read after {anchor}")
        return {"behavior_id": bid, "stimulus_index": inputs.get(anchor),
                "passive": anchor is None, "stimulus": anchor or "baseline",
                "read_indices": indices, "comparison": check["comparison"]}

    return actions, labels, validate_bindings(checks, compile_check)


def timeline(actions, labels):
    """Only planned waits, not RPC overhead, wall-clock deadlines or simulator timestamps."""
    minimum = maximum = end_min = end_max = 0
    rows, holds, active = [], [], {}
    elapsed = {"delay": 0, "inline_sample": 0, "gate_max": 0}
    anchor = None
    for i, (label, action) in enumerate(zip(labels, actions, strict=True)):
        args = action["arguments"]
        op = action["operation"]
        offset = action.get("offset_ms")
        if offset is not None:
            finish = offset + args.get("duration_ms", 0)
            rows.append({"step": label, "after_index": anchor, "start_wait_ms": [minimum+offset, maximum+offset],
                         "end_wait_ms": [minimum+finish, maximum+finish], **action})
            end_min, end_max = max(end_min, minimum+finish), max(end_max, maximum+finish)
            continue
        anchor = i
        rows.append({"step": label, "start_wait_ms": [minimum, maximum], **action})
        if op == "wokwi_set_control":
            channel = (args["partId"], args["control"])
            previous = active.get(channel)
            if previous and previous[0]["value"] == args["value"]:
                rows[-1]["repeated_value"] = True
                continue
            if previous:
                hold, start = previous
                parts = {k: elapsed[k] - start[k] for k in elapsed}
                fixed = parts["delay"] + parts["inline_sample"]
                hold.update(until_index=i, breakdown_ms=parts, range_ms=[fixed, fixed + parts["gate_max"]])
            hold = {"channel": ".".join(channel), "value": args["value"], "step": label, "from_index": i,
                    "range_ms": None}
            holds.append(hold)
            active[channel] = (hold, elapsed.copy())
        if op in {"wokwi_stop_simulation", "wokwi_restart_simulation", "wokwi_start_simulation"}:
            active.clear()
        elapsed["delay"] += args.get("milliseconds", 0)
        elapsed["inline_sample"] += args.get("duration_ms", 0)
        elapsed["gate_max"] += args.get("timeout_ms", 0)
        minimum = elapsed["delay"] + elapsed["inline_sample"]
        maximum = minimum + elapsed["gate_max"]
    # Compare relative waits, not absolute min/max from different gate outcomes.
    for i, row in enumerate(rows):
        if "after_index" not in row:
            continue
        for j in range(i + 1, len(rows)):
            if rows[j]["operation"] not in {"wokwi_set_control", "wokwi_write_serial"}:
                continue
            start = row["offset_ms"]
            stop = start + row["arguments"].get("duration_ms", 0)
            gap = [rows[j]["start_wait_ms"][k] - row["start_wait_ms"][k] + start
                   for k in range(2)]
            if stop >= gap[0]:
                row["next_input"] = {"index": j, "step": rows[j]["step"], "relative_ms": gap,
                    "risk": ("starts_at_or_after_change" if start >= gap[1] else
                             "touches_boundary" if stop == gap[0] else "may_span_change")}
            break
    return {"basis": "cumulative host waits only; gates conditional; RPC and simulation time excluded",
            "total_wait_ms": [max(minimum, end_min), max(maximum, end_max)], "actions": rows,
            "foreground_wait_ms": [minimum, maximum], "holds": holds,
            "hold_ranges_ms": [h["range_ms"] for h in holds if h["range_ms"] is not None]}
