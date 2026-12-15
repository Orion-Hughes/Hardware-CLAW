import unittest

from hardware_claw.coordinator.completion import completion_message
from hardware_claw.projects.review_status import review_highlights


class CompletionTests(unittest.TestCase):
    def render(self, project=None, nodes=(), **changes):
        return completion_message("  用户的需求\n第二行", {}, dict(
            project=project, graph_nodes=nodes, status="completed", tokens_reported=1000,
            usage_complete=True, model_responses=2, elapsed_seconds=3, **changes))

    def test_mixed_runtime_and_static_counts(self):
        items = [dict(item_id=str(j), scope=s, priority=p, verdict=v, reason=r) for j, (s, p, v, r) in enumerate([
            ("runtime", "required", "pass", "OK"), ("static", "required", "pass", "静态检查"),
            ("runtime", "advisory", "unverified", "不是必需项"), ("runtime", "required", "unverified", "未测脉宽")])]
        hi = review_highlights({"items": items})
        text = self.render(dict(project_id="sample", version=3, build="pass", simulation="observed",
            delivery_status="ready_for_vscode", behavior="unverified", simulation_folder="folder",
            evaluation={"highlights": hi}))
        for token in ("用户的需求 第二行", "编译通过", "必需运行检查 1/2", "未测脉宽", "folder", "1,000 tokens"):
            self.assertIn(token, text)
        self.assertNotIn("不是必需项", text)

    def test_fail_and_unfinished_repair(self):
        text = self.render(dict(project_id="sample", version=3, build="fail", simulation="not_run",
            delivery_status="incomplete", behavior="not_run"),
            [{"node":"repair"}, {"node":"review", "status":"blocked"}])
        for word in ("编译失败", "未做功能验收", "未完成修后复审"):
            self.assertIn(word, text)

    def test_all_failures_are_named_separately_from_unknowns(self):
        items = [dict(item_id=str(j), scope="static", criterion=f"条件{j}", reason=f"原因{j}",
                      priority=p, verdict=v) for j, (p, v) in enumerate([
                          ("required", "unverified"), ("required", "fail"),
                          ("advisory", "fail"), ("required", "fail")])]
        text = self.render(dict(project_id="sample", version=5, behavior="fail",
            evaluation={"review_ref": "ref", "overall": "fail", "highlights": review_highlights({"items": items})}))
        self.assertIn("正式审查：未通过", text)
        self.assertIn("待确认（0）：条件0 — 原因0", text)
        for j, suffix in [(1, ""), (2, "，建议项"), (3, "")]:
            self.assertIn(f"未通过（{j}{suffix}）：条件{j} — 原因{j}", text)

    def test_unreadable_delivery_is_not_no_project(self):
        self.assertIn("无法读取当前交付记录", self.render(delivery_read_error="ProjectError"))
