"""Host-owned report formatting and validation, including historical saved plans."""
import json
from ..coordinator.store import WorkflowError
from ..projects.service import digest
from .verification_context import project_identity


def render_plan(record):
    lines = ["# 仿真计划（未执行）", "",
             f"工程：{record['project_id']}，版本：{record['project_version']}", "",
             "工具驱动规划；尚未执行仿真或功能验收。",
             "at_ms是宿主相对时间，不是精确仿真时序；工具返回不等于功能通过。",
             "", "## 总体审查", "", record.get("review_summary", "历史计划未记录独立审查摘要。"),
             "", "## 需求", ""]
    lines.extend(f"- {r['id']}：{r['description']}（原文行{r['source_line']}）"
                 for r in record["requirements"])
    for scenario, timeline, compiled in zip(record["test_plan"], record["timelines"], record["compiled"]):
        lines.extend(["", f"## {scenario['test_id']}：{scenario['reason']}", "",
                      "关联需求：" + ", ".join(scenario["requirement_ids"]),
                      "预期：" + scenario["expected_observable"], "",
                      "|计划时间 ms|动作|通道|值|观察预期|", "|---:|---|---|---|---|"])
        for event in timeline["events"]:
            cells = [event["at_ms"], event["action"], event["channel"],
                     json.dumps(event.get("value"), ensure_ascii=False), event.get("expected") or ""]
            lines.append("| " + " | ".join(str(v).replace("|", "\\|").replace("\n", "<br>") for v in cells) + " |")
        lines.append(f"\n程序转换：{len(compiled['actions'])}个操作，{len(compiled['observations'])}个采证点；未执行。")
    lines.extend(["", "## 覆盖缺口", ""])
    lines.extend("- " + ", ".join(g["requirement_ids"]) + "：" + g["reason"] for g in record["gaps"])
    lines.extend(["", "工程就绪检查、声明式判据、原始请求与工具记录见同目录文件。"])
    return "\n".join(lines) + "\n"


def validate_saved_plan(coordinator, ref):
    record = coordinator.store.record(coordinator.task_id, ref)
    payload = {k: v for k, v in record.items() if k != "plan_sha256"}
    if (record.get("kind") != "verification_plan" or record.get("execution_performed") is not False
            or record.get("stage_run_id") != coordinator.store.load(coordinator.task_id)["active_run"]
            or record.get("project_identity") != project_identity(coordinator.project)
            or not record.get("compiled")
            or record.get("plan_sha256") != digest(json.dumps(payload, ensure_ascii=False, sort_keys=True))):
        raise WorkflowError("UNPROVEN_COMPLETION", "缺少本次当前工程的有效规划记录")
    if record.get("input_contract_sha256"):
        from .verification_inputs import prepare_acceptance_input
        folder = coordinator.project.meta / "verification_plans" / record["run_id"]
        saved = json.loads((folder / "input-checks.json").read_text("utf8"))
        checked = prepare_acceptance_input(coordinator.project, {
            "expected_project_version": record["project_version"],
            "original_request": saved["requirements_basis"]["task_original"],
            "user_request": saved["requirements_basis"]["planning_request"],
        })
        if record["input_contract_sha256"] != digest(json.dumps(checked, ensure_ascii=False, sort_keys=True)):
            raise WorkflowError("UNPROVEN_COMPLETION", "工程/固件/交付或输入证据已变化；旧计划不能用于当前工程。")
        from ..catalog import KnowledgeCatalog
        catalog = KnowledgeCatalog()
        for source, checksum in record.get("knowledge_sources", {}).items():
            if digest(catalog._bytes(source, prefixes=("upstream/", "guidance/", "platforms/")).decode("utf8")) != checksum:
                raise WorkflowError("UNPROVEN_COMPLETION", "规划依赖的资料内容已变化。")
    return record
