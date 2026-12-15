"""Host-built existing-project context and explicit coordinator review dispatch."""
from ..coordinator.store import WorkflowError


def modification_context(coordinator, expected_version):
    project = coordinator._check_project_version(expected_version)
    design = project.get("design")
    if not design:
        raise WorkflowError("DESIGN_REQUIRED", "modify需要已有工程设计；新建工程先完成选型。")
    ids = [design["board_id"], *(c["hardware_id"] for c in design["components"])]
    # The project's committed design is the hardware scope, not a fabricated
    # selection success. Current programming sources are still read by Agent2.
    build = project.get("build")
    return {
        "project_id": project["project_id"], "project_version": project["version"],
        "requirements": project["requirements"], "design": design,
        "hardware_ids": sorted(set(ids)), "files": project["files"],
        "gpio_map": coordinator.project.gpio_map(project["version"]),
        "file_check": project.get("file_check"),
        "build": {k: v for k, v in build.items() if k != "log_tail"} if isinstance(build, dict) else build,
        "preserve": ["original_requirements", "hardware_scope", "unaffected_implementation"],
        "source_ref": f"project:{project['project_id']}:v{project['version']}:background",
        "source_read_tool": "read_project_file",
    }


def dispatched_review(coordinator, handoff_ref, expected_version):
    """Only the main coordinator can request a version-bound review repair."""
    coordinator._check_project_version(expected_version)
    handoff = coordinator.store.record(coordinator.task_id, handoff_ref)
    if (handoff.get("stage") != "verification" or handoff.get("status") != "completed"
            or not handoff.get("result", {}).get("review_report_ref")):
        raise WorkflowError("INVALID_REVIEW_REFERENCE", "review_from必须是本任务已完成的工程审查交接。")
    from .project_review_records import checked_review, dispatchable_repairs
    record = checked_review(coordinator, handoff["result"]["review_report_ref"])
    if record["stage_run_id"] != handoff_ref:
        raise WorkflowError("UNPROVEN_REVIEW", "审查报告不属于指定的阶段交接。")
    if not dispatchable_repairs(record):
        raise WorkflowError("NO_ACTIONABLE_REPAIR", "审查没有可派发的工程修改项；运行故障须定位当前源码或配置中对应的机制。")
    return handoff


def review_dispatch(coordinator, handoff):
    """Report to the parent only; never invoke generation inside verification."""
    from .project_review_records import checked_review, dispatchable_repairs
    ref = handoff["result"]["review_report_ref"]
    report = checked_review(coordinator, ref)
    if report["stage_run_id"] != handoff["run_id"]:
        raise WorkflowError("UNPROVEN_REVIEW", "工程审查报告与显式阶段交接不一致。")
    repairs = dispatchable_repairs(report)
    available = bool(repairs)
    if available:
        try:
            coordinator.check_budget()
        except WorkflowError as exc:
            if exc.code not in {"TOKEN_BUDGET", "VERIFICATION_TOKEN_BUDGET"}:
                raise
            # Keep all findings in the final reply, but do not schedule another stage.
            available = False
    repair_ids = {i["item_id"] for i in repairs}
    from ..coordinator.followup import evidence_offer
    return {
        "review_feedback": {
            "review_report_ref": ref, "project_version": report["project_version"],
            "overall": report["result"]["overall"], "functional_verdict": report["result"]["functional_verdict"],
            "repair_requests": [{k: i.get(k) for k in ("item_id", "criterion", "severity", "actual", "root_cause",
                                                       "alternative_check", "recommendation", "behavior_ids")} |
                                {"locations": [{k: e[k] for k in ("ref", "start_line", "end_line") if k in e}
                                               for e in i["evidence"]]} for i in repairs],
            "held_repair_item_ids": [i["item_id"] for i in report["repair_requests"] if i["item_id"] not in repair_ids],
            "nonrepair_failures": [{k: i.get(k) for k in ("item_id", "criterion", "severity", "actual", "next_action", "recommendation")}
                                   for i in report["items"] if i["verdict"] == "fail" and i["item_id"] not in repair_ids],
            "evidence_request_count": len(report["evidence_requests"]),
            "evidence_followup": evidence_offer(coordinator, report, coordinator.store.load(coordinator.task_id)) if not repairs else None,
        },
        "repair_action": {
            "available": available, "requires_user_repair_authorization": True,
            "tool": "run_stage" if available else None,
            "args": {
                "stage": "generation", "generation_mode": "modify",
                "review_from": handoff["run_id"],
                "expected_task_version": coordinator.store.load(coordinator.task_id)["version"],
                "expected_project_version": report["project_version"],
                "objective": "集中修复指定审查报告中的全部明确工程错误，保留需求及未受影响实现，README记录变更；提交候选供程序检查编译。",
            } if available else None,
            "note": "主Agent根据用户授权决定是否派发；子Agent互不调用。缺证据不作为代码修复项。",
        },
    }
