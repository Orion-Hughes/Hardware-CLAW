"""Budget-safe partial report. Read committed review data only; never publish an acceptance."""
import json

from ..projects.service import atomic_json


BUDGET_STOPS = frozenset({"TOKEN_BUDGET", "VERIFICATION_TOKEN_BUDGET"})


def write_partial_review(folder, project_id, version, code, events, *, source=None):
    draft_file = (source or folder) / "review-draft.json"
    try:
        draft = json.loads(draft_file.read_text("utf8"))
    except (OSError, ValueError):
        draft = {}
    items = draft.get("items", {})
    host = draft.get("host_items", {})
    behaviors = draft.get("behaviors", {})
    assessed = {b for i in items.values() if i["scope"] == "runtime" and i["priority"] == "required"
                and i["verdict"] != "not_applicable" for b in i.get("behavior_ids", [])}
    gap = [b for b in behaviors if b not in assessed]
    counts = {key: sum(i["verdict"] == key for i in items.values())
              for key in ("pass", "fail", "unverified", "not_applicable")}
    rejected = [e["name"] for e in events if e["kind"] == "tool"
                and e.get("result", {}).get("error_code") in BUDGET_STOPS]
    overview = (f"已登记 {len(host)} 项程序检查、{len(items)} 项审查判断"
                f"（通过 {counts['pass']}、未通过 {counts['fail']}、未验证 {counts['unverified']}、"
                f"不适用 {counts['not_applicable']}）；"
                + (f"{len(gap)}/{len(behaviors)} 项已登记行为缺少必要运行评价。"
                   if behaviors else "尚未登记待验行为。"))
    info = dict(project_id=project_id, version=version, stop_reason=code, summary=overview,
                path=str(folder / "partial-review.md"))
    atomic_json(folder / "partial-review.json", {
        **info, "kind": "partial_review", "draft_revision": draft.get("revision"),
        "counts": counts, "host_items": host, "items": items, "behaviors": behaviors,
        "unassessed_behaviors": gap, "budget_rejected_tools": rejected,
        "evidence_requests": draft.get("evidence_requests", {})})
    lines = ["# 部分审查报告", "", f"工程：`{project_id}` v{version}。停止原因：`{code}`。",
             "", overview, "", "仅汇总本次已保存记录；不是正式验收结论，不触发修复。"]
    if rejected:
        lines.extend(["", "预算拦截的操作（其参数不作为结果）：" + "、".join(dict.fromkeys(rejected)) + "。"])
    for title, rows in (("程序检查", host), ("已登记的审查判断", items)):
        lines.extend(["", f"## {title}", ""])
        for ident, item in rows.items():
            lines.append(f"- {ident} [{item['verdict']}] {item['criterion']}：{item['actual']}")
        if not rows:
            lines.append("无已保存记录。")
    if gap:
        lines.extend(["", "## 尚无必要运行评价的行为", "",
                      *(f"- {b}：{behaviors[b]['expected']}" for b in gap)])
    pending = folder / "partial-review.md.tmp"
    pending.write_text("\n".join(lines) + "\n", encoding="utf8")
    pending.replace(info["path"])
    return info
