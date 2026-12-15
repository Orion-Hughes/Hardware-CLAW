"""Production entrypoint/policy regressions. No API, simulator or device access."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from langchain_core.messages import AIMessage

from hardware_claw import limits
from hardware_claw.application import application_capabilities, create_application_coordinator
from hardware_claw.coordinator import Coordinator, TaskStore
from hardware_claw.coordinator.evidence import read_task_evidence
from hardware_claw.coordinator.store import ROOT
from hardware_claw.stages.review_simulation import SimulationPolicy
from hardware_claw.stages.verification import attach_verification
from hardware_claw.web import delivery_message, review_message


class ApplicationPermissionsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        base = ROOT / "temp" / "application-permission-tests"
        base.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=base)
        self.addCleanup(self.tmp.cleanup)
        self.store = TaskStore(Path(self.tmp.name))
        self.ident = self.store.create()

    def test_host_policy_survives_registration_rebinding_and_resume(self):
        c = create_application_coordinator(self.ident, store=self.store)
        self.assertTrue(c.state()["runtime_permissions"]["simulation"]["enabled"])
        self.assertEqual(application_capabilities()["verification"]["max_sessions_per_review"],
                         limits.SIMULATION_CALLS)
        for _ in range(2):
            attach_verification(c, None)
            self.assertTrue(c.executors["verification"].simulation_policy.enabled)
            self.assertTrue(read_task_evidence(c, "index", None, None, 0, 3000)[
                "simulation_execution_enabled"])
        resumed = create_application_coordinator(self.ident, store=self.store)
        attach_verification(resumed, None)
        self.assertTrue(resumed.executors["verification"].simulation_policy.enabled)
        # Library/offline callers do not silently gain paid execution.
        offline = Coordinator(self.ident, store=self.store)
        attach_verification(offline, None)
        self.assertFalse(offline.executors["verification"].simulation_policy.enabled)

    def test_explicit_host_policy_cannot_be_overridden_by_old_executor(self):
        c = create_application_coordinator(self.ident, store=self.store)
        attach_verification(c, None)
        c.simulation_policy = SimulationPolicy(enabled=False)
        attach_verification(c, None)
        self.assertFalse(c.executors["verification"].simulation_policy.enabled)
        self.assertFalse(c.state()["runtime_permissions"]["simulation"]["enabled"])

    def test_live_delivery_overlays_artifact_authorization_without_mutating_it(self):
        c = create_application_coordinator(self.ident, store=self.store)
        artifact = {"simulation_execution_enabled": False, "behavior": "unverified"}
        c.project = SimpleNamespace(delivery=lambda: artifact)
        self.assertTrue(c.delivery_state()["simulation_execution_enabled"])
        self.assertEqual(c.delivery_state()["behavior"], "unverified")
        self.assertFalse(artifact["simulation_execution_enabled"])

    def test_web_verdicts_are_not_hardcoded_unverified(self):
        for verdict in ("pass", "fail", "unverified"):
            text = review_message({"overall": verdict, "functional_verdict": verdict,
                                   "execution_performed": verdict != "unverified"})
            self.assertIn(f"功能结论 `{verdict}`", text)
            self.assertNotIn("实际功能未验证", text)
            delivery = delivery_message({"project_id": "fixture", "version": 1,
                "delivery_status": "ready_for_vscode", "build": "pass", "simulation": "observed",
                "behavior": verdict, "simulation_execution_enabled": True})
            self.assertIn({"pass": "功能通过", "fail": "功能未通过", "unverified": "功能未完全验证"}[verdict], delivery)

    async def test_actual_web_handler_uses_policy_and_runtime_registration(self):
        import app
        from tests.test_coordinator import ParentModel
        session = {"history": [], "coordinator_task_id": self.ident}
        captured = []

        class Graph:
            async def astream(graph_self, inputs, **kwargs):
                yield {"select": {"status": "needs_input", "summary": "fixture only"}}

        def build(coordinator, *, with_review, resume_evidence=False):
            self.assertFalse(resume_evidence)
            self.assertTrue(with_review)
            captured.append(coordinator)
            self.assertTrue(coordinator.executors["verification"].simulation_policy.enabled)
            return Graph()

        with patch.object(app.cl, "user_session", SimpleNamespace(
                get=lambda key: session.get(key), set=lambda key, value: session.__setitem__(key, value))), \
             patch.object(app, "TaskStore", return_value=self.store), \
             patch.object(app, "create_model", return_value=ParentModel()), \
             patch.object(app, "save_chat", new=AsyncMock()), \
             patch.object(app.cl, "Message", side_effect=lambda **kw: SimpleNamespace(send=AsyncMock())), \
             patch.object(app.cl, "Text", side_effect=lambda **kw: kw), \
             patch("hardware_claw.create_runtime.create_project_graph", side_effect=build):
            await app.respond(SimpleNamespace(content="offline fixture only"))
            # Each new web turn constructs a Coordinator and reattaches builtins.
            await app.respond(SimpleNamespace(content="offline fixture followup"))
        self.assertEqual(len(captured), 2)
        self.assertTrue(all(c.simulation_authorization()["enabled"] for c in captured))
        response = await app.identity(None)
        health = json.loads(response.body)
        self.assertTrue(health["capabilities"]["verification"]["simulation"])
        self.assertFalse(health["capabilities"]["flashing"]["agent_execution"])
        self.assertEqual(health["token_budget"], 10_000_000)
        for stage in ("COORDINATOR", "SELECTION", "GENERATION", "VERIFICATION"):
            self.assertEqual(health["capabilities"]["limits"][f"{stage}_TOTAL_TOKENS"], health["token_budget"])

    async def test_resume_shows_live_observation_and_incomplete_review_not_old_card(self):
        import app
        session, sent = {}, []
        delivery = {"project_id": "fixture", "version": 18, "delivery_status": "ready_for_vscode",
            "build": "pass", "simulation": "observed", "behavior": "unverified",
            "evaluation": {"status": "review_incomplete", "stop_reason": "TOKEN_BUDGET", "session_count": 2}}
        project = SimpleNamespace(id="fixture", get=lambda: {"version": 18}, delivery=lambda: delivery)

        class Message:
            def __init__(self, **kw):
                self.content, self.id = kw["content"], None
            async def send(self):
                sent.append(self.content)
            def to_dict(self):
                return {"id": self.id, "content": self.content}

        thread = {"id": "fixture-thread", "steps": []}
        with patch.object(app.cl, "user_session", SimpleNamespace(
                get=lambda key: session.get(key), set=lambda key, value: session.__setitem__(key, value))), \
             patch.object(app, "chat_store", return_value=SimpleNamespace(get=lambda *args: {"project_id": "fixture"})), \
             patch.object(app.ProjectService, "open", return_value=project), \
             patch.object(app.cl, "Message", Message):
            await app.resume(thread)
        self.assertIn("已取得仿真观测", sent[0])
        self.assertIn("功能未完全验证", sent[0])
        self.assertIn("审查未完成：累计 token 预算到限", sent[0])
        self.assertEqual(thread["steps"][-1]["content"], sent[0])
