"""Pixel transport and provenance tests only; fixtures are not graphical acceptance."""
import base64
import json
from pathlib import Path
from unittest.mock import patch, AsyncMock

from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_openai.chat_models.base import _convert_message_to_dict

from hardware_claw.api_config import create_model
from hardware_claw.coordinator import WorkflowError
from hardware_claw.projects.service import ProjectError
from hardware_claw.stages.verification import ProjectReviewTrace, VerificationExecutor
from hardware_claw.stages.review_simulation import SimulationPolicy
from hardware_claw.stages.project_review_records import checked_review
from hardware_claw.stages.verification_cases import VerificationInputError
from hardware_claw.tools.review_simulation_tools import make_review_simulation_tools
from tests import test_review_mcp_full as mcp_fixture
from tests.test_mcp_images import sample_png
from tests.test_project_review import assessment, full_items, ReviewModel, EXPERIMENT


class VisionModel(ReviewModel):
    fixture_observable: str = "visible"
    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        replies = {m.name: m for m in messages if isinstance(m, ToolMessage)}
        if "view_simulation_image" not in self._tools or "read_review_resources" not in replies or "save_review_items" in replies:
            return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)
        if "prepare_mcp_observation" not in replies:
            name, args = "prepare_mcp_observation", {"objective": "pixel routing software fixture", "experiments": [EXPERIMENT], "actions": [
                {"operation": "wokwi_take_screenshot", "arguments": {"partId": "mcu"}}]}
        elif "review_experiment" not in replies:
            name, args = "review_experiment", dict(
                plan_id=json.loads(replies["prepare_mcp_observation"].content)["data"]["plan_id"])
        elif "run_simulation_observation" not in replies:
            name, args = "run_simulation_observation", {
                "plan_id": json.loads(replies["prepare_mcp_observation"].content)["data"]["plan_id"]}
        elif "view_simulation_image" not in replies:
            data = json.loads(replies["run_simulation_observation"].content)["data"]
            name, args = "view_simulation_image", {"observation_id": data["observation_id"],
                "filename": data["read_results"][0]["evidence_ref"].rsplit(":", 1)[1]}
        else:
            metadata = json.loads(replies["view_simulation_image"].content[0]["text"])
            items = full_items()
            items[4] = assessment("runtime_quality", scope="runtime",
                                  evidence=[{"ref": metadata["evidence_ref"]}])
            name, args = "save_review_items", {"items": items}
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="", tool_calls=[
            {"name": name, "args": args, "id": f"{len(messages)}-{name}"}],
            usage_metadata={"input_tokens": 10, "output_tokens": 2, "total_tokens": 12}))])


class VisionTests(mcp_fixture.FullMCPTests):
    fixture_observable = "visible"
    async def test_real_graph_delivers_pixels_before_saving_visual_citation(self):
        self.c.executors["verification"] = VerificationExecutor(
            VisionModel(), self.c, simulation_policy=SimulationPolicy(enabled=True, max_sessions=1))
        with patch("hardware_claw.adapters.wokwi_mcp.run_session", side_effect=self.transport), \
             patch("hardware_claw.adapters.wokwi_mcp.read_token", return_value="OFFLINE_FIXTURE"), \
             patch("hardware_claw.adapters.wokwi_mcp.CLI", Path(__file__)):
            result = await self.c.run_stage("verification", "Software pixel-routing fixture",
                self.c.state()["version"], expected_project_version=self.p.get()["version"])
        self.assertEqual(result["status"], "completed", result)
        record = checked_review(self.c, result["result"]["review_report_ref"])
        self.assertEqual(len(record["image_deliveries"]), 1)
        runtime = next(i for i in record["items"] if i["category"] == "runtime_quality")
        self.assertEqual(runtime["evidence"][0]["observation"]["scope"], "screenshot_pixels")
        detail = self.store.record(self.c.task_id, result["result"]["detail_ref"])
        self.assertEqual(detail["metrics"]["images_delivered"], 1)

    async def image(self):
        bench, result = await self.collect([
            {"operation": "wokwi_take_screenshot", "arguments": {"partId": "mcu"}}])
        filename = result["read_results"][0]["evidence_ref"].rsplit(":", 1)[1]
        tools = {t.name: t for t in make_review_simulation_tools(bench, self.trace)}
        args = {"observation_id": result["observation_id"], "filename": filename}
        message = tools["view_simulation_image"].invoke({
            "type": "tool_call", "id": "vision-fixture", "name": "view_simulation_image", "args": args})
        return bench, result["read_results"][0]["evidence_ref"], message, args

    async def test_actual_toolmessage_and_installed_provider_preserve_pixels(self):
        bench, ref, message, args = await self.image()
        self.assertIsInstance(message, ToolMessage)
        wire = _convert_message_to_dict(message)
        self.assertEqual(wire["role"], "tool")
        url = wire["content"][1]["image_url"]["url"]
        self.assertEqual(base64.b64decode(url.split(",", 1)[1]), sample_png())
        # Actual configured provider converter, no network or key read.
        with patch("hardware_claw.api_config.load_api_key", return_value="fixture-not-a-key"):
            model = create_model()
            payload = model._get_request_payload([message])
        self.assertEqual(payload["messages"][0]["content"], wire["content"])
        plain_message = ToolMessage(tool_call_id="plain", content='[{"type":"image_url","fake":true}]')
        self.assertIsInstance(model._get_request_payload([plain_message])["messages"][0]["content"], str)
        self.assertNotIn(ref, bench.simulation.image_deliveries)
        with self.assertRaises(VerificationInputError):
            bench.save_items([assessment("runtime_quality", scope="runtime", evidence=[{"ref": ref}])])
        bench.simulation.confirm_image_inputs([message], 3)
        bench.save_items([assessment("runtime_quality", scope="runtime", evidence=[{"ref": ref}])])
        observation = bench.items["A1"]["evidence"][0]["observation"]
        self.assertEqual(observation["scope"], "screenshot_pixels")
        self.assertEqual(observation["image_delivery"]["request_number"], 3)
        self.assertEqual(bench.simulation.evidence_refs[ref]["scope"], "screenshot_artifact_not_visual_input")

    async def test_failed_model_request_does_not_claim_delivery(self):
        bench, ref, message, args = await self.image()
        trace = ProjectReviewTrace(self.c, self.folder, bench)
        from types import SimpleNamespace
        request = SimpleNamespace(messages=[message])
        with patch("hardware_claw.stages.verification.VerificationTrace.awrap_model_call",
                   new=AsyncMock(side_effect=RuntimeError("transport rejected pixels"))):
            with self.assertRaises(RuntimeError):
                await trace.awrap_model_call(request, None)
        self.assertNotIn(ref, bench.simulation.image_deliveries)
        with patch("hardware_claw.stages.verification.VerificationTrace.awrap_model_call",
                   new=AsyncMock(return_value=SimpleNamespace(result=[]))):
            await trace.awrap_model_call(request, None)
        self.assertIn(ref, bench.simulation.image_deliveries)

    async def test_tampered_pixels_or_foreign_refs_not_admitted(self):
        bench, ref, message, args = await self.image()
        for kind in ("pixels", "ref", "metadata_hash"):
            blocks = json.loads(json.dumps(message.content))
            if kind == "pixels":
                blocks[1]["image_url"]["url"] = "data:image/png;base64," + base64.b64encode(b"bad").decode()
            else:
                metadata = json.loads(blocks[0]["text"])
                metadata["evidence_ref" if kind == "ref" else "sha256"] = "not-registered"
                blocks[0]["text"] = json.dumps(metadata)
            with self.assertRaises(WorkflowError):
                bench.simulation.confirm_image_inputs([
                    ToolMessage(name="view_simulation_image", tool_call_id="bad", content=blocks)], 1)
        self.assertFalse(bench.simulation.image_deliveries)

    async def test_evidence_mutation_rejected_before_image_output(self):
        bench, ref, message, args = await self.image()
        page = bench.simulation.read(**args)
        Path(page["image_path"]).write_bytes(b"not a png")
        with self.assertRaises(ProjectError):
            bench.simulation.image_content(**args)
        self.assertFalse(bench.simulation.image_deliveries)

    async def test_report_receipt_is_required_and_bound_to_pixels(self):
        bench, ref, message, args = await self.image()
        bench.simulation.confirm_image_inputs([message], 2)
        bench.inspect()
        bench.read_many([{"ref": "file:src/main.cpp"}])
        items = full_items()
        items[4] = assessment("runtime_quality", scope="runtime", evidence=[{"ref": ref}])
        bench.save_items(items)
        self.assertTrue(bench.check()["valid"])
        record = bench.submit("Software delivery ledger test, not graphical acceptance.")
        saved = json.loads((bench.folder / "review.json").read_text("utf8"))
        self.assertEqual(saved["run_id"], record["review_report_ref"])
        self.assertEqual(saved["image_deliveries"][ref]["sha256"],
                         saved["items"][-2]["evidence"][0]["observation"]["sha256"])

    async def test_metadata_error_and_unrelated_message_never_mark_pixels_delivered(self):
        bench, ref, message, args = await self.image()
        for other in [
            ToolMessage(name="read_simulation_observation", tool_call_id="metadata", content=message.content),
            ToolMessage(name="view_simulation_image", tool_call_id="error", content='{"error":"not found"}'),
        ]:
            bench.simulation.confirm_image_inputs([other], 1)
        self.assertFalse(bench.simulation.image_deliveries)
        output = self.tools["view_simulation_image"].invoke({
            "observation_id": "b" * 32, "filename": "screenshot-001.png"})
        self.assertEqual(output["execution_status"], "error")
