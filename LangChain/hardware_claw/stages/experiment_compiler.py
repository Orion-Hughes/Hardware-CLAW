"""Compile foreground controls/gates and independent read windows against one revision."""
import math

from ..contracts.simulation_mcp import InspectSimulationInput, MCP_COMBINED_WAIT_MS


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


def compile_experiment(context, steps, checks, observations=None, *, continuous=False):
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
            raise ValueError(f"{read['id']}: choose during=timed input or delay (no offset) OR after=step with optional offset_ms")
        pending.setdefault(during or after, []).append(read)

    def schedule(*, inside_delay=False):
        reads_here = pending.pop(name, [])
        if inside_delay:
            pending[name] = [read for read in reads_here if not read.get("during")]
            reads_here = [read for read in reads_here if read.get("during")]
        for read in reads_here:
            offset = read.get("offset_ms", 0)
            target = read.get("channel")
            part = read.get("part_id")
            duration = read.get("duration_ms")
            if read.get("during"):
                hold = item.get("duration_ms")
                if (name not in inputs and not inside_delay) or not hold:
                    raise ValueError(f"{read['id']}: during needs a timed set, press, pulse or delay; otherwise use after")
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
        optional = {"observe": {"since", "channel"}, "set": {"duration_ms"},
                    "wait_event": {"since", "until_event"} if continuous else set()}.get(op, set())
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
            if continuous and any(read.get("during") for read in pending.get(name, [])):
                # An explicit host-only start anchor keeps after=delay at its original end.
                emit("wait", milliseconds=0)
                schedule(inside_delay=True)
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
                if continuous:
                    schedule()
                continue
            start = item.get("since") or latest
            if start and start not in inputs:
                raise ValueError(f"{name}: since must be an earlier stimulus from {list(inputs)}")
            window = {"since_action": inputs[start]} if start else {}
            if op == "wait_event":
                event = events.get(item["event"])
                if not event:
                    raise ValueError(f"{name}: use an event ID from {list(events)} or observe without a gate")
                until = item.get("until_event")
                if until and (until not in events or events[until]["contains"] == event["contains"]):
                    raise ValueError(f"{name}: until_event must be a different declared exit event from {list(events)}")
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
        raise ValueError(f"observations.after needs an input, delay, wait_event or inline snapshot; during needs a timed input or delay; invalid: {list(pending)}")
    try:
        InspectSimulationInput(expected_version=context["project_version"], actions=actions)
    except ValueError as exc:
        # Expanded actions include synthetic restores and split holds. Give the
        # planner a correction in *its own step IDs*; never reschedule silently.
        total = sum(a.get("arguments", {}).get(k, 0) for a in actions
                    for k in ("milliseconds", "timeout_ms", "duration_ms"))
        excess = total - MCP_COMBINED_WAIT_MS
        if excess > 0:
            choices = sorted((s["timeout_ms"], s["id"]) for s in steps
                             if s["op"] == "wait_event" and s["timeout_ms"] > excess)
            if choices:
                edits = " 或 ".join(f"{name}.timeout_ms={ms-excess}" for ms, name in choices[:3])
                raise ValueError(f"总等待 {total}ms 超限 {excess}ms。保持其他参数不变，任选一个调整："
                                 f"{edits}。若不足以覆盖实际过程，请拆分实验，不缩短被测刺激。{exc}") from exc
        raise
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
    preview = timeline(actions, labels)["actions"] if not continuous and inputs and observations else None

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


def check_interval_roles(events, roles, behaviors):
    """Avoid spending a session on an interval silently broken by unclassified samples."""
    clocks = set()
    for behavior in behaviors:
        pair = behavior.get("firmware_interval")
        if not pair or "?" in pair:
            continue
        prefixes = {events.get(k, {}).get("clock_prefix") for k in pair}
        if len(prefixes) == 1 and None not in prefixes:
            clocks.update(prefixes)
    missing = [k for k, v in events.items() if v.get("clock_prefix") in clocks and k not in roles]
    if missing and len(missing) + len(roles) <= 32:
        raise ValueError(f"event_roles 缺少同一时钟的事件 {missing}。按源码补全，尤其是区间内周期输出用 sample；"
                         "input_ack/transition/completion 是边沿，不确定用 unknown（出现时中断计时）。无需改动步骤。")


def check_interval_windows(steps, checks, behaviors, events):
    """A positive duration test must reach its endpoint, not stop at the onset."""
    steps_by_id = {step["id"]: (i, step) for i, step in enumerate(steps)}
    def validate(check):
        bid = check["behavior_id"]
        pair = behaviors.get(bid, {}).get("firmware_interval")
        if not pair or "?" in pair or check.get("fixed_window"):
            return
        clocks = {events.get(key, {}).get("clock_prefix") for key in pair}
        if len(clocks) != 1 or not all(clocks):
            return
        start = steps_by_id.get(check.get("stimulus"), (-1, None))[0]
        if any(i > start and s["op"] == "wait_event" and s["event"] == pair[1]
               and s["id"] in check["evidence"] for i, s in enumerate(steps)):
            return
        raise ValueError(f"{bid}: 测完整 {pair} 时，在刺激后、后续干预前加入 wait_event(event={pair[1]},"
                         "timeout_ms=足够的宿主等待上限)，把它加入该项 evidence，并用串口读数覆盖起点。"
                         "只有刻意限时、打断或反例实验才在这条 check 标记 fixed_window=true。")
    validate_bindings(checks, validate)


def check_interval_plan(steps, checks, behaviors, events, roles):
    """Return missing roles and missing endpoints together, before spending a session."""
    issues = []
    try:
        check_interval_roles(events, roles, (behaviors.get(c["behavior_id"], {}) for c in checks))
    except ValueError as exc:
        issues.append(str(exc))
    try:
        check_interval_windows(steps, checks, behaviors, events)
    except BindingErrors as exc:
        issues.extend(exc.issues)
    if issues:
        raise BindingErrors(issues)


def execution_spec(context, named, actions, experiments):
    """Host-only scheduling metadata, never passed as MCP arguments."""
    labels = named["labels"]
    steps = {s["id"]: s for s in named["steps"]}
    events = context["capabilities"].get("observability", {}).get("events", {})
    drives = [i for i, a in enumerate(actions) if a["operation"] in {"wokwi_set_control", "wokwi_write_serial"}]
    roles = named.get("event_roles", {})
    if roles.keys() - events.keys() or any(v not in {"sample", "input_ack", "transition", "completion", "unknown"}
                                           for v in roles.values()):
        raise ValueError(f"event_roles: use declared IDs {list(events)} and sample/input_ack/transition/completion/unknown")
    baseline = {i for ex in experiments if ex["passive"] for i in ex["read_indices"]}
    baseline.update(i for i, label in enumerate(labels) if drives and i < drives[0]
                    and steps.get(label, {}).get("op") == "snapshot")
    restores, guards = {}, {}
    for i, label in enumerate(labels):
        step = steps.get(label, {})
        if step.get("op") in {"press", "pulse"} and labels.index(label) == i:
            restores[str(i)] = max(j for j in drives if labels[j] == label)
        if step.get("until_event"):
            if not any(j > i for j in drives):
                raise ValueError(f"{label}: until_event protects the next input; add one or omit until_event")
            guards[str(i)] = step["until_event"]
    return {"version": 2, "labels": labels, "baseline": sorted(baseline) if drives else [],
            "restores": restores, "guards": guards, "event_roles": roles,
            "events": {k: {f: v[f] for f in ("contains", "clock_prefix") if v.get(f)} for k,v in events.items()}}


def interval_scope(plan, experiment):
    """Explain which later inputs precede the bound endpoint. Never infer causality."""
    named = plan.get("named")
    bid = experiment["behavior_id"]
    pair = plan.get("behavior_snapshot", {}).get(bid, {}).get("firmware_interval")
    if not named or not pair or "?" in pair or not experiment["read_indices"]:
        return None
    check = next(c for c in named["checks"] if c["behavior_id"] == bid)
    rows = plan["timeline"]["actions"]
    anchor = experiment.get("stimulus_index")
    start = anchor if anchor is not None else -1
    ends = {s["id"] for s in named["steps"] if s["op"] == "wait_event" and s["event"] == pair[1]}
    stop = next((i for i in sorted(experiment["read_indices"]) if i > start and rows[i]["step"] in ends), None)
    # A named press/pulse includes its own release. Do not treat it as a second stimulus.
    boundary = stop if stop is not None else max(experiment["read_indices"])
    changes = list(dict.fromkeys(r["step"] for r in rows[start + 1:boundary]
                   if r["operation"] in {"wokwi_set_control", "wokwi_write_serial"}
                   and not r.get("repeated_value") and r["step"] != check.get("stimulus")))
    return {"fixed_window": bool(check.get("fixed_window")), "events": pair,
            "endpoint_wait": rows[stop]["step"] if stop is not None else None,
            "later_inputs": changes}


def interval_notes(scopes):
    notes = []
    for bid, scope in scopes.items():
        changes = ", ".join(scope["later_inputs"])
        if scope["fixed_window"]:
            notes.append(f"{bid}: 限时/中断对照，后续输入：{changes or '无'}。"
                         "若还要验完整时长，另跑不打断的路径；未到终点不等于固件失败。")
        elif changes:
            notes.append(f"{bid}: 等到 {scope['endpoint_wait'] or scope['events'][1]} 前还会施加 {changes}。"
                         "核对是否会重置、暂停或打断计时；若会，移至终点后或另做中断对照。")
    return notes


def timing_notes(view, experiments=(), spec=None):
    """Surface ambiguous scheduling choices without guessing the intended test."""
    notes = []
    rows = view["actions"]
    captures = {}
    boot_gate = None
    first_drive = {}
    warned = set()
    if spec:
        anchors = [k for k,v in spec.get("event_roles", {}).items() if v in {"transition", "completion"}]
        if anchors and not any(r["operation"] == "wait_serial" for r in rows):
            notes.append("当前没有状态同步。若检查完整过程或终态，先将终点作为 wait_event 并绑定读数，"
                         "再截图或施加下一输入；不能用固定延时猜完成。候选事件：" + ", ".join(anchors) +
                         "。若测试固定长度刺激或明确要中途打断，不必等终点。")
    for row in rows:
        name = row["step"]
        if row["operation"] == "wokwi_take_screenshot" and "after_index" in row:
            slot = (row["after_index"], row["offset_ms"], row["arguments"]["partId"])
            previous = captures.setdefault(slot, name)
            if previous != name:
                notes.append(f"{previous} 与 {name} 对同一器件安排在同一时刻，不能证明随时间变化或保持。"
                             "如需比较，使用不同 offset_ms 或不同阶段的锚点。")
        if row.get("next_input"):
            change = row["next_input"]["step"]
            if change == rows[row["after_index"]]["step"]:
                when = ("从恢复时或恢复后开始" if row["next_input"]["risk"] == "starts_at_or_after_change"
                        else "可能触及自动恢复边界")
                notes.append(f"{name} {when}（{change}）；核对要观测的是保持期间还是恢复后。")
            else:
                notes.append(f"{name} 可能碰到或跨过 {change} 的输入变化；若要先读完，用串行 snapshot 或移到保持区间内。")
        if row.get("repeated_value"):
            notes.append(f"{name} 重发同值，不产生新边沿。")
        if row["operation"] == "wokwi_set_control":
            a = row["arguments"]
            first_drive.setdefault((a["partId"], a["control"], a["value"]), name)
        if row["operation"] == "wait_serial" and "since_action" in row["arguments"]:
            drive = rows[row["arguments"]["since_action"]]
            a = drive["arguments"]
            if drive["operation"] == "wokwi_set_control":
                earlier = first_drive[(a["partId"], a["control"], a["value"])]
                if earlier != drive["step"] and drive["step"] not in warned:
                    warned.add(drive["step"])
                    notes.append(f"{earlier} 已施加过与 {drive['step']} 相同的输入，可能先触发 {name} 所等的事件。"
                                 "恢复输入不等于重置状态。若非必须的多次操作，先独立跑完整路径，短刺激另测；"
                                 "若确需重复，确认中间已返回可再次触发的状态。")
        if row["operation"] == "wait_serial" and "since_action" not in row["arguments"]:
            boot_gate = name
            notes.append(f"{name} 在第一次输入前等待；确认启动时无需外部刺激即可发生。")
        if (row["operation"] == "wokwi_read_serial" and row.get("required_before_input")
                and boot_gate is None and row["start_wait_ms"][0] == 0):
            notes.append(f"{name} 启动后立即读串口，空读会阻断 {row['required_before_input']}。"
                         "启动同步优先用已声明的就绪事件 wait_event；确需基线时用有时长的 observe。")
        if row["operation"] == "sample_serial" and "since_action" not in row["arguments"] and "after_index" not in row:
            notes.append(f"{name} 只采窗口内新行，可能错过已打印的启动事件；一次性地标用 wait_event 回看启动历史。")
        if (row["operation"] == "sample_serial" and row.get("required_before_input")
                and boot_gate is not None):
            notes.append(f"{name} 是强制基线，在 {boot_gate} 后若无新行会阻断 {row['required_before_input']}。"
                         f"只验证启动事件时直接绑定 {boot_gate}，不要额外要求新行；确需周期输出时才保留。")
    for hold in view["holds"]:
        if hold["range_ms"] is None and hold["channel"].endswith(".pressed") and hold["value"] == 1:
            notes.append(f"{hold['step']} 将一直保持按下，set 的 duration_ms 只延时；要松开请用 press 或显式 set=0。")
    for ex in experiments:
        stimulus = ex.get("stimulus_index")
        bound = [rows[i] for i in ex["read_indices"]]
        extra = [r["step"] for r in bound if r["operation"] == "sample_serial" and "after_index" in r]
        if extra and any(r["operation"] == "wait_serial" or
                         (r["operation"] == "sample_serial" and "since_action" in r["arguments"]
                          and "after_index" not in r) for r in bound):
            notes.append(f"{ex['behavior_id']}: 另绑的局部串口窗口 {', '.join(extra)} 必须各有新行。"
                         "事件后可能静默；若只需事件或全程记录，保留辅助采样但从 evidence 移除它。"
                         "若确实要核对该窗口的新输出，则保留绑定。")
        if stimulus is None:
            continue
        for index in ex["read_indices"]:
            read = rows[index]
            since = read["arguments"].get("since_action")
            if (read["operation"] == "sample_serial" and "offset_ms" not in read
                    and since is not None and since > stimulus):
                start = rows[stimulus]["step"]
                notes.append(f"{ex['behavior_id']}: {read['step']} 从 {rows[since]['step']} 开始，"
                             f"不含 {start} 到该输入前的串口；若要覆盖全程，在此 observe 指定 since={start}。")
    return notes


def timeline(actions, labels, spec=None):
    """Only planned waits, not RPC overhead, wall-clock deadlines or simulator timestamps."""
    minimum = maximum = end_min = end_max = 0
    rows, holds, active = [], [], {}
    elapsed = {"delay": 0, "inline_sample": 0, "gate_max": 0}
    anchor = None
    barrier = set((spec or {}).get("baseline", []))
    first = True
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
        if first and op in {"wokwi_set_control", "wokwi_write_serial"}:
            first = False
            for j in barrier:
                rows[j]["required_before_input"] = label
                if "after_index" in rows[j]:
                    minimum, maximum = [max(a, b) for a, b in zip((minimum, maximum), rows[j]["end_wait_ms"])]
            elapsed["delay"] = minimum - elapsed["inline_sample"]
            elapsed["gate_max"] = maximum - minimum
        rows.append({"step": label, "start_wait_ms": [minimum, maximum], **action})
        if spec and op == "wait_serial":
            # Snapshot by value. Later changes close holds but must not change this preview.
            rows[-1]["held_controls"] = {
                h["channel"]: {"value": h["value"], "step": h["step"], "from_index": h["from_index"]}
                for h, _ in active.values()
            }
        if spec and str(i) in spec["guards"]:
            rows[-1]["until_event"] = spec["guards"][str(i)]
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
        if "after_index" not in row or "required_before_input" in row:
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
    if spec and max(maximum, end_max) > 150000:
        raise ValueError("Baseline barrier plus remaining schedule exceeds 150000ms; reduce offsets or waits")
    return {**({"version": spec["version"], "serial": "shared continuous capture"} if spec else {}),
            "basis": "cumulative host waits only; gates conditional; RPC and simulation time excluded",
            "total_wait_ms": [max(minimum, end_min), max(maximum, end_max)], "actions": rows,
            "foreground_wait_ms": [minimum, maximum], "holds": holds,
            "hold_ranges_ms": [h["range_ms"] for h in holds if h["range_ms"] is not None]}
