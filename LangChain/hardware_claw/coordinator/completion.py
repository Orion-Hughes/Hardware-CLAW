"""Render the main agent's final reply from current delivery evidence, without a model call."""
import json
import re

from ..projects.review_status import load_review
from ..projects.service import safe_path


def brief(value, limit):
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def review_context(project, delivery, basis):
    """Only the repair's exact finalized report and the current bound observation attempt."""
    context = {}
    evaluation = delivery.get("evaluation") or {}
    if evaluation.get("review_ref") or delivery.get("project_id") != project.id:
        return context
    if basis and basis["version"] < delivery["version"]:
        try:
            old, _ = load_review(project, basis["report"])
            if old["stage_run_id"] == basis["handoff"] and old["project_version"] == basis["version"]:
                context["prior_repair"] = {"version": old["project_version"], "items": [
                    {"id": i["item_id"], "criterion": i["criterion"], "actual": i.get("actual", "")} for i in old["repair_requests"]
                    if i["item_id"] in basis["item_ids"]]}
        except (OSError, ValueError, KeyError, TypeError):
            pass
    ref = evaluation.get("attempt_ref")
    if (evaluation.get("status") == "review_incomplete" and evaluation.get("version") == delivery["version"]
            and isinstance(ref, str) and re.fullmatch(r"[a-f0-9]{32}", ref)):
        try:
            draft = safe_path(project.meta, f"reviews/{ref}/review-draft.json")
            if draft.stat().st_size <= 4_000_000:
                items = json.loads(draft.read_text("utf8"))["items"].values()
                context["draft_failures"] = [{"id": i["item_id"], "actual": i["actual"]}
                                             for i in items if i["verdict"] == "fail"]
        except (OSError, ValueError, AttributeError, KeyError, TypeError, RecursionError):
            pass
    return context


def delivery_lines(project):
    evaluation = project.get("evaluation") or {}
    status = {"ready_for_vscode": "已导出 VS Code 工程", "generated_not_simulated": "已导出工程",
              "incomplete": "工程尚未交付"}.get(project.get("delivery_status"), "交付状态未知")
    build = {"pass": "编译通过", "fail": "编译失败", "not_run": "未编译"}.get(project.get("build"), "未确认编译结果")
    lines = [f"生成：`{project['project_id']}` v{project['version']}，{build}，{status}。"]
    sim = {"observed": "已取得仿真观测", "not_run": "未运行仿真", "execution_failed": "仿真执行失败",
           "evidence_invalid": "仿真证据校验失败"}.get(project.get("simulation"), project.get("simulation") or "无仿真记录")
    verdict = {"pass": "功能通过", "fail": "功能未通过", "unverified": "功能未完全验证",
               "not_run": "未做功能验收"}.get(project.get("behavior"), "无功能结论")
    hi = evaluation.get("highlights") or {}
    count = f"；必需运行检查 {hi['runtime_pass']}/{hi['runtime_total']} 项通过" if hi.get("runtime_total") else ""
    lines.append(f"检查：{sim}；{verdict}{count}。")
    if hi.get("simulation_notice"):
        lines.append(hi["simulation_notice"])
    if evaluation.get("review_ref"):
        result = {"pass": "通过", "fail": "未通过", "unverified": "未完全验证"}
        lines.append("正式审查：" + result.get(evaluation.get("overall"), "无总体结论") + "。")
    for i in hi.get("issues", []):
        label = "未通过" if i["verdict"] == "fail" else "待确认"
        advisory = "，建议项" if i.get("priority") == "advisory" else ""
        criterion = brief(i.get("criterion"), 95)
        lines.append(f"{label}（{i['id']}{advisory}）：{criterion + ' — ' if criterion else ''}{brief(i['reason'], 150)}")
    if evaluation.get("status") == "review_incomplete":
        reason = evaluation.get("stop_reason")
        lines.append("审查未完成：" + ({"TOKEN_BUDGET": "累计 token 预算到限", "VERIFICATION_TOKEN_BUDGET": "审查阶段 token 预算到限"}.get(reason, reason) or "尚未提交终稿") + "；本版无正式结论。")
    if project.get("simulation_folder"):
        lines.append(f"打开工程：`{project['simulation_folder']}`")
    return lines


def completion_message(question, outcome, summary):
    project, nodes = summary.get("project"), summary["graph_nodes"]
    lines = [f"需求：{brief(question, 320)}"]
    if project:
        lines.extend(delivery_lines(project))
        for i in summary.get("draft_failures", []):
            lines.append(f"本版草稿发现（{i['id']}，非终稿）：{brief(i['actual'], 220)}")
        prior = summary.get("prior_repair") or {}
        for i in prior.get("items", []):
            lines.append(f"上版派修（v{prior['version']}，{i['id']}，不是本版判定）："
                         f"{brief(i['criterion'], 90)} — {brief(i['actual'], 140)}")
    elif summary.get("delivery_read_error"):
        lines.append(f"生成与检查：无法读取当前交付记录（{summary['delivery_read_error']}）。")
    else:
        lines.extend(["生成：未取得可交付的工程。", "检查：没有可报告的工程验收结果。"])
    if partial := summary.get("partial_review"):
        lines.append(f"本次预算到限，已生成部分审查报告（非终稿）：{partial['summary']}")
    last_repair = max((j for j, n in enumerate(nodes) if n["node"] == "repair"), default=-1)
    if last_repair >= 0:
        reviewed = any(n["node"] == "review" and n.get("status") == "completed" for n in nodes[last_repair + 1:])
        lines.append("修复：" + ("已执行修改并复审。" if reviewed else
                     "已提交修改，未完成修后复审。" if nodes[last_repair].get("status") == "completed" else
                     "已进入修改阶段，未完成修后复审。"))
    stop_explained = ((project or {}).get("evaluation") or {}).get("stop_reason") and outcome.get("stage") == "verification"
    if summary.get("error_code") or (not stop_explained and not outcome.get("delivery_scope") and summary["status"] != "completed"):
        stage = {"selection": "选型", "generation": "生成", "verification": "审查"}.get(outcome.get("stage"), "流程")
        reason = summary.get("error_code") or brief(outcome.get("summary"), 160) or summary["status"]
        lines.append(f"{stage}停止：{reason}")
    tokens = summary["tokens_reported"]
    usage = "用量未返回" if tokens is None else f"{tokens:,} tokens" + ("" if summary["usage_complete"] else "（部分用量）")
    lines.append(f"用量：{summary['model_responses']} 次模型响应，{usage}，耗时 {summary['elapsed_seconds']} 秒。")
    return "\n\n".join(lines)
