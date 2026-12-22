"""Host aggregation, report rendering, and current-version review handoffs."""
import json
from ..contracts.simulation_mcp import CI_QUOTA_NOTICE, quota_exhausted
from ..coordinator.store import WorkflowError
from ..projects.service import HOST_OWNED_VSCODE_FILES, digest
from .verification_context import project_identity


def localized_runtime_cause(item):
    """Require a causal claim and a project location; their meaning remains a model judgment."""
    def source_location(citation):
        path = citation.get("ref", "").removeprefix("file:")
        return (citation.get("kind") == "source"
                and (path in HOST_OWNED_VSCODE_FILES or path.lower().endswith((".c", ".cpp", ".ino", ".h", ".hpp")))
                and citation.get("start_line") is not None and citation.get("end_line") is not None)

    return bool((item.get("root_cause") or "").strip() and (item.get("alternative_check") or "").strip()) and any(
        source_location(citation) for citation in item["evidence"])


def dispatchable_repairs(record):
    return [i for i in record["repair_requests"]
            if i["scope"] != "runtime" or localized_runtime_cause(i)]


def render_review(record):
    result = record["result"]
    lines = ["# 工程审查报告", "", f"工程：{record['project_id']} · 版本：{record['project_version']}",
             f"审查已完成；整体结论：{result['overall']}；实际功能：{result['functional_verdict']}。",
             ("已取得仿真观测。" if record["execution_performed"] else "未确认启动仿真。")
             + "本阶段未重新编译板端工程或烧录。",
             *(["PC 控制实验仅覆盖虚拟输入下的应用逻辑，不证明板端时序、外设或画面。",
                *[f"- [{key}](controller/{key}.json) · {value['status']} · 比较：{value['matches']}"
                  for key, value in record["controller_tests"].items()]] if record.get("controller_tests") else []),
             *([CI_QUOTA_NOTICE] if quota_exhausted(record.get("simulation_observations", [])) else []),
             "", "## 总体说明", "", record["summary"], "", "## 审查项", ""]
    for bid, b in record.get("behaviors", {}).items():
        links = [i["item_id"] for i in record["items"] if bid in i.get("behavior_ids", [])]
        lines += [f"- {bid}（需求行 {b['requirement_lines']}）：{b['precondition']} → {b['expected']}；"
                  f"输出：{b['observable']}；关联：{', '.join(links)}"]
    for item in record["items"]:
        lines += [f"### {item['item_id']} · {item['category']} · {item['verdict']}", "",
                  item["criterion"], "",
                  f"- 范围：{item['scope']}；必要性：{item['priority']}；严重程度：{item['severity']}",
                  f"- 事实/观察状态：{item['actual']}", f"- 判断理由：{item['reason']}",
                  *[f"- {bid} 程序记录的不符（最多六项）："
                    + "；".join(f"{v['label']}：实测 {v['actual']}，实验预期 {v['expected']}" for v in values)
                    for bid, values in item.get("controller_mismatches", {}).items()],
                  *(f"- {bid} 固件时差（{' → '.join(bound['events'])}）："
                    + "；".join(f"seq {v['seq'][0]} → {v['seq'][1]}：{v['delta_ms']} ms" for v in bound["measurements"])
                    for bid, bound in item.get("measured_intervals", {}).items()),
                  "- 证据：" + ", ".join(e["ref"] for e in item["evidence"]),
                  *([f"- 根因定位（模型判断）：{item['root_cause']}"] if item.get("root_cause") else []),
                  *([f"- 反证核查：{item['alternative_check']}"] if item.get("alternative_check") else []),
                  f"- 下一步：{item['next_action']}；{item.get('recommendation') or '无'}", ""]
    lines += ["## 需修改工程的项目", ""]
    lines += [f"- {i['item_id']}：{i['recommendation']}" for i in record["repair_requests"]]
    lines += ["", "## 补充证据请求（未执行）", ""]
    lines += [f"- {r['request_id']} · {r['method']}：{r['objective']}" for r in record["evidence_requests"]]
    comparison = record.get("comparison", {})
    if comparison.get("previous_review_ref"):
        lines += ["", "## 跨轮问题追踪", "",
                  f"上一轮：{comparison['previous_review_ref']} · v{comparison['previous_version']}。",
                  "状态由程序按模型关联及当前结论汇总；历史通过不自动继承。", ""]
        lines += [f"- {r['previous_item_id']} → {', '.join(r['current_item_ids']) or '未关联'}：{r['status']}"
                  for r in comparison["items"]]
        lines += ["", "本轮新增失败：" + (", ".join(comparison["new_failures"]) or "无"), ""]
    lines += ["", "计数由程序汇总，不生成无依据百分制分数。每轮请求/响应、来源和用量见同目录。", ""]
    return "\n".join(lines)


def checked_review(coordinator, ref):
    record = coordinator.store.record(coordinator.task_id, ref)
    body = {k: v for k, v in record.items() if k != "report_sha256"}
    if (record.get("kind") != "project_review"
            or record.get("report_sha256") != digest(json.dumps(body, ensure_ascii=False, sort_keys=True))
            or record.get("project_identity") != project_identity(coordinator.project)):
        raise WorkflowError("UNPROVEN_REVIEW", "审查归属、内容哈希或工程版本不匹配。")
    folder = coordinator.project.meta / "reviews" / record["run_id"]
    disk = json.loads((folder / "review.json").read_text("utf8"))
    if disk != record:
        raise WorkflowError("UNPROVEN_REVIEW", "本地审查文件与登记报告不一致。")
    from .project_review_context import review_context
    context = review_context(coordinator, record["baseline_request"] | {"expected_project_version": record["project_version"]})
    if record["input_checks_sha256"] != digest(json.dumps(context["input_checks"], ensure_ascii=False, sort_keys=True)):
        raise WorkflowError("STALE_REVIEW", "构建或交付证据已变化，不能复用旧审查。")
    if record["knowledge_sources"] != {r: d["sha256"] for r, d in context["documents"].items()}:
        raise WorkflowError("STALE_REVIEW", "审查采用的硬件/API资料已变化。")
    check_runtime_evidence(coordinator.project, record)
    return record


def check_runtime_evidence(project, record):
    """Shared current evidence validation for handoffs and public status."""
    from ..adapters.wokwi_mcp import read_evidence
    from .controller_review import read_test
    tests = record.get("controller_tests", {})
    for binding in tests.values():
        test = read_test(project.meta / "reviews" / record["run_id"], binding)
        if test["project_identity"] != record["project_identity"] or test["matches"] != binding["matches"]:
            raise WorkflowError("UNPROVEN_REVIEW", "控制实验不属于当前审查版本。")
    observations = {o["observation_id"]: o for o in record.get("simulation_observations", [])}
    for item in record["items"]:
        for citation in item["evidence"]:
            if citation["kind"] == "controller":
                binding = tests.get(item.get("controller_test_id"))
                if not binding or binding["sha256"] != citation["sha256"]:
                    raise WorkflowError("UNPROVEN_REVIEW", "控制实验引用与登记不一致。")
            if citation["kind"] != "runtime":
                continue
            binding = citation["observation"]
            observation = observations.get(binding["observation_id"])
            if observation is None or binding["filename"] not in observation["files"]:
                raise WorkflowError("UNPROVEN_REVIEW", "运行证据不属于本次审查。")
            actual = read_evidence(project, record["project_version"],
                                   observation["adapter_attempt"], binding["filename"], 0, 1)
            if actual["sha256"] != binding["sha256"]:
                raise WorkflowError("STALE_REVIEW", "审查引用的运行证据已变化。")
            if binding["scope"] == "screenshot_pixels":
                delivery = record.get("image_deliveries", {}).get(citation["ref"])
                if not delivery or delivery != binding.get("image_delivery") or delivery["sha256"] != actual["sha256"]:
                    raise WorkflowError("UNPROVEN_REVIEW", "视觉结论缺少与截图哈希绑定的模型输入记录。")


def validate_saved_review(coordinator, ref):
    record = checked_review(coordinator, ref)
    if record["stage_run_id"] != coordinator.store.load(coordinator.task_id)["active_run"]:
        raise WorkflowError("UNPROVEN_REVIEW", "不能使用另一次阶段报告冒充当前审核完成。")
    return record


def generation_review_feedback(coordinator, request):
    """Deliver the complete actionable batch, not unknowns as speculative code edits."""
    latest = request.get("review_from") or request.get("current_handoffs", {}).get("verification")
    handoffs = request.get("handoffs", [])
    handoff = next((h for h in handoffs if h["run_id"] == latest), None)
    if latest is not None and handoff is None and request.get("review_from"):
        raise WorkflowError("INVALID_REVIEW_REFERENCE", "指定审查交接未传入本次任务。")
    if latest is None:
        # A selection handoff may invalidate the latest-stage pointer without
        # changing the project. Explicit same-task input_refs may still carry
        # its version-bound review; never invent a report or choose arbitrarily.
        candidates = [h for h in handoffs if h.get("stage") == "verification"
                      and h.get("status") == "completed" and h.get("result", {}).get("review_report_ref")]
        if len(candidates) > 1:
            raise WorkflowError("AMBIGUOUS_REVIEW_REFERENCE", "有多个显式审查交接，请只提供本次要修复的一份。")
        handoff = candidates[0] if candidates else None
    ref = (handoff or {}).get("result", {}).get("review_report_ref")
    if not ref:
        return None
    record = checked_review(coordinator, ref)
    if record["stage_run_id"] != handoff["run_id"]:
        raise WorkflowError("UNPROVEN_REVIEW", "工程审查报告与显式阶段交接不一致。")
    repairs = dispatchable_repairs(record)
    return {"review_report_ref": ref, "project_version": record["project_version"],
            "overall": record["result"]["overall"],
            "comparison": record.get("comparison"),
            "previous_changes": record.get("change_summary", []),
            "repair_requests": [{k: i.get(k) for k in ("item_id", "criterion", "actual", "reason",
                                                       "recommendation", "severity", "evidence", "root_cause", "alternative_check",
                                                       "behavior_ids", "observation_basis", "measured_intervals")}
                                for i in repairs],
            "held_repair_item_ids": [i["item_id"] for i in record["repair_requests"] if i not in repairs],
            "instruction": "按整批问题修复。运行故障先复核引用行的因果解释和反证；历史未定位的运行修复建议须重新审查。"
                           "保留验收基线，改动后交回审查。"}
