"""Bounded, host-derived comparison context; past claims are never current evidence."""
import difflib
from ..projects.service import digest
from ..projects.review_status import load_review, latest_review_pointer


def comparison_context(coordinator, request, state):
    project = coordinator.project
    pointer = latest_review_pointer(project)
    ref = pointer.get("review_ref") if pointer else None
    if not ref:
        # Compatibility with reviews saved before the status overlay existed.
        handoffs = request.get("handoffs", [])
        for handoff in reversed(handoffs):
            if handoff.get("stage") == "verification" and handoff.get("status") == "completed":
                ref = handoff.get("result", {}).get("review_report_ref")
                if ref:
                    break
            if handoff.get("stage") == "generation" and handoff.get("review_from"):
                prior = coordinator.store.record(coordinator.task_id, handoff["review_from"])
                ref = prior.get("result", {}).get("review_report_ref")
                break
    if not ref:
        return {"status": "first_review", "previous_review_ref": None, "items": [], "changed_files": []}
    previous, snapshot = load_review(project, ref)
    if pointer and (pointer["report_sha256"] != previous["report_sha256"]
                    or pointer["project_version"] != previous["project_version"]):
        raise ValueError("Historical review pointer changed")
    if previous["project_version"] > state["version"]:
        raise ValueError("Historical review is newer than current revision")
    changes = []
    for name in sorted(snapshot["files"].keys() | state["files"].keys()):
        before, after = snapshot["files"].get(name), state["files"].get(name)
        if before != after:
            changes.append({"path": name, "before_sha256": digest(before) if before is not None else None,
                            "after_sha256": digest(after) if after is not None else None})
    return {"status": "comparison_required", "previous_review_ref": ref,
            "previous_version": previous["project_version"], "current_version": state["version"],
            "previous_report_sha256": previous["report_sha256"],
            "requirements_changed": snapshot["requirements"] != state["requirements"],
            "changed_files": changes,
            "items": [{k: item.get(k) for k in (
                "item_id", "producer", "category", "scope", "priority", "criterion", "verdict",
                "actual", "reason", "next_action", "recommendation", "root_cause", "evidence")}
                for item in previous["items"]],
            "previous_comparison": previous.get("comparison"),
            "source_files": snapshot["files"],
            "note": "历史结论只用于问题追踪，不是当前运行证据；未改源码也不自动继承通过。"}


def history_overview(history):
    return {k: v for k, v in history.items() if k not in {"source_files", "previous_comparison", "items"}} | {
        "items": [{k: i[k] for k in ("item_id", "category", "scope", "priority", "criterion", "verdict")}
                  | {"detail_ref": "history:item:" + i["item_id"]}
                  for i in history["items"]],
        "detail_ref": "report:review_history" if history["items"] else None,
        "diff_ref": "report:changes" if history.get("changed_files") else None,
        "instruction": "每个上轮模型审查项用previous_item_ids关联当前评价，可合并，不重新生成旧ID；"
                       "疑点用各项detail_ref单独读取，修改细节用diff_ref。"}


def changes_resource(history, files):
    changes = []
    for change in history.get("changed_files", []):
        name = change["path"]
        diff = list(difflib.unified_diff(history["source_files"].get(name, "").splitlines(),
                        files.get(name, "").splitlines(), fromfile="previous/" + name,
                        tofile="current/" + name, lineterm=""))
        # Diffs are navigation/history, never a substitute for reading current source.
        changes.append(change | {"diff": diff[:160], "diff_truncated": len(diff) > 160,
                                 "current_source_ref": "file:" + name if name in files else None})
    return {"files": changes, "instruction": "差异为程序计算；截断有明确标记，正式结论引用当前源码/观测。"}


def comparison_result(history, items, host_items):
    rows, missing = [], []
    for old in history["items"]:
        current = ([host_items[old["item_id"]]] if old["producer"] == "host_program"
                   and old["item_id"] in host_items else
                   [item for item in items.values() if old["item_id"] in item.get("previous_item_ids", [])])
        if not current:
            missing.append(old["item_id"])
        verdicts = {i["verdict"] for i in current}
        if not current:
            status = "unverified"
        elif "fail" in verdicts:
            status = "persistent" if old["verdict"] == "fail" else "regressed" if old["verdict"] == "pass" else "newly_confirmed"
        elif old["verdict"] == "not_applicable" and verdicts == {"not_applicable"}:
            status = "not_applicable"
        elif "unverified" in verdicts or verdicts == {"not_applicable"}:
            status = "unverified"
        else:
            status = "resolved" if old["verdict"] == "fail" else "confirmed" if old["verdict"] == "unverified" else "maintained"
        rows.append({"previous_item_id": old["item_id"], "previous_verdict": old["verdict"],
                     "current_item_ids": [i["item_id"] for i in current], "status": status})
    return {"previous_review_ref": history.get("previous_review_ref"),
            "previous_version": history.get("previous_version"), "items": rows,
            "missing_previous_items": missing,
            "new_failures": [i["item_id"] for i in items.values()
                             if i["verdict"] == "fail" and not i.get("previous_item_ids")]}
