"""Complete MCP exposure with offline transports; fixtures are not acceptance answers."""
import base64
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from hardware_claw.contracts.simulation_mcp import OPERATIONS
from hardware_claw.contracts.review_simulation import PrepareMCPObservationInput
from hardware_claw.projects.service import atomic_json
from hardware_claw.coordinator import WorkflowError
from hardware_claw.stages.review_simulation import SimulationPolicy
from hardware_claw.stages.verification_cases import VerificationInputError
from hardware_claw.tools.review_simulation_tools import make_review_simulation_tools
from tests import test_review_simulation as fixtures
from tests.test_mcp_images import sample_png
from tests.test_project_review import assessment


class FullMCPTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.ObservationRuntimeTests.asyncSetUp
    asyncTearDown = fixtures.ObservationRuntimeTests.asyncTearDown
    make_bench = fixtures.ObservationRuntimeTests.make_bench

    async def transport(self, work, actions, token):
        records = [{"operation": "wokwi_start_simulation", "status": "ok"}]
        for index, action in enumerate(actions, 1):
            name = f"response-{index:03d}.json"
            payload = {"content": [{"type": "text", "text": "OFFLINE TRANSPORT ONLY"}]}
            record = {"operation": action.operation, "status": "ok", "evidence": name}
            if action.operation == "wokwi_take_screenshot":
                artifact = f"screenshot-{index:03d}.png"
                (work / artifact).write_bytes(sample_png())
                record["artifact"] = artifact
                payload = {"content": [{"type": "image", "mimeType": "image/png",
                                       "data": base64.b64encode(sample_png()).decode()}]}
            elif action.operation == "wokwi_export_vcd":
                artifact = f"waveform-{index:03d}.vcd"
                (work / artifact).write_text(
                    "$timescale 1ns $end\n$var wire 1 ! fixture $end\n$enddefinitions $end\n#0\n0!\n#1\n1!\n",
                    encoding="utf8")
                record["artifact"] = artifact
            elif action.operation == "read_resource":
                payload["contents"] = [{"text": "FULL RESOURCE FIXTURE", "uri": "fixture-only"}]
            elif action.operation == "list_tools":
                payload["structuredContent"] = {"tools": [{"name": "fixture-listed-tool"}]}
            atomic_json(work / name, payload)
            records.append(record)
        records.append({"operation": "wokwi_stop_simulation", "status": "ok"})
        return {"execution_status": "completed", "records": records}

    async def collect(self, actions, *, sessions=1):
        bench = self.make_bench(SimulationPolicy(enabled=True, max_sessions=sessions))
        from tests.test_project_review import EXPERIMENT
        plan = bench.simulation.prepare_mcp("Offline full interface fixture", actions, experiments=[
            EXPERIMENT | {"read_indices": [0]}] if actions[0]["operation"] == "wokwi_take_screenshot" else [])
        sim = bench.simulation
        from tests.test_review_simulation import approve
        approve(sim, plan)
        with patch("hardware_claw.adapters.wokwi_mcp.run_session", side_effect=self.transport), \
             patch("hardware_claw.adapters.wokwi_mcp.read_token", return_value="OFFLINE_FIXTURE"), \
             patch("hardware_claw.adapters.wokwi_mcp.CLI", Path(__file__)):
            result = await bench.simulation.run(plan["plan_id"])
        return bench, result

    async def test_complete_operations_exposed_without_paths_or_arbitrary_spawn(self):
        capabilities = self.bench.simulation.capabilities()
        self.assertEqual(set(capabilities["mcp_operations"]), set(OPERATIONS))
        self.assertIn("prepare_mcp_observation", self.tools)
        reply = self.tools["prepare_mcp_observation"].invoke({
            "objective": "fixture", "actions": [{"operation": "list_tools"}]})
        self.assertEqual(reply["execution_status"], "ok", reply)
        blocked = await self.tools["run_simulation_observation"].ainvoke({
            "plan_id": reply["data"]["plan_id"]})
        self.assertEqual(blocked["error_code"], "SIMULATION_EXECUTION_DISABLED")

    async def test_invalid_parts_pins_and_redundant_start_are_rejected(self):
        for action in [
            {"operation": "wokwi_read_pin", "arguments": {"partId": "mcu", "pin": "invented"}},
            {"operation": "wokwi_take_screenshot", "arguments": {"partId": "missing"}},
            {"operation": "wokwi_start_simulation"},
        ]:
            with self.subTest(action=action), self.assertRaises(VerificationInputError):
                self.bench.simulation.prepare_mcp("fixture", [action])
        with self.assertRaises(ValueError):
            PrepareMCPObservationInput(objective="fixture", actions=[{
                "operation": "read_resource", "arguments": {"name": "../DS_Api.txt"}}])

    async def test_visible_stimulus_needs_post_input_image_not_serial_or_next_boot(self):
        from tests.test_project_review import EXPERIMENT
        self.bench.behaviors["B1"]["observable"] = "visible"
        capture = {"operation":"wokwi_take_screenshot","arguments":{"partId":"mcu"}}
        write = {"operation":"wokwi_write_serial","arguments":{"text":"input"}}
        wait = {"operation":"wait_serial","arguments":{"contains":"ready","timeout_ms":1000}}
        for ops in ([capture,write,wait],[capture,write,{"operation":"wokwi_restart_simulation"},capture]):
            with self.assertRaisesRegex(ValueError,"AFTER"):
                self.bench.simulation.prepare_mcp("test",ops,experiments=[EXPERIMENT|{"read_indices":[0,len(ops)-1]}])
        self.bench.simulation.prepare_mcp("test",[capture,write,wait,capture],experiments=[EXPERIMENT|{"read_indices":[0,3]}])
        self.bench.simulation.prepare_mcp("test",[capture,write],experiments=[EXPERIMENT|{"read_indices":[0],"passive":True}])

    async def test_restarts_reserve_budget_before_any_execution(self):
        bench = self.make_bench(SimulationPolicy(enabled=True, max_sessions=1))
        plan = bench.simulation.prepare_mcp("fixture", [
            {"operation": "wokwi_restart_simulation"}, {"operation": "wokwi_get_status"}])
        self.assertEqual(plan["session_cost"], 2)
        with self.assertRaises(WorkflowError) as error:
            await bench.simulation.run(plan["plan_id"])
        self.assertEqual(error.exception.code, "OBSERVATION_SESSION_BUDGET")
        self.assertEqual(bench.simulation.sessions_used, 0)
        self.mocks[0].assert_not_called()

    async def test_png_and_vcd_return_real_artifact_not_export_ack(self):
        # The offline transport supplies a trace; declare the matching capability.
        with self.assertRaises(VerificationInputError):
            self.bench.simulation.prepare_mcp("unwired", [{"operation": "wokwi_export_vcd"}])
        self.context["io_map"]["outputs"]["vcd"] = {
            "action": "read", "operation": "wokwi_export_vcd", "arguments": {}}
        bench, result = await self.collect([
            {"operation": "wokwi_take_screenshot", "arguments": {"partId": "mcu"}},
            {"operation": "wokwi_export_vcd"},
        ])
        png = result["read_results"][0]
        self.assertTrue(png["evidence_ref"].endswith(".png"))
        page = bench.simulation.read(result["observation_id"], png["evidence_ref"].rsplit(":", 1)[1])
        self.assertTrue(page["image"]["complete"])
        self.assertEqual(Path(page["image_path"]).read_bytes(), sample_png())
        self.assertNotIn("base64", bench.simulation.evidence_text(png["evidence_ref"]))
        vcd = result["read_results"][1]["evidence_ref"]
        self.assertIn("$timescale", bench.simulation.evidence_text(vcd))
        with self.assertRaises(VerificationInputError):
            bench.save_items([assessment("runtime_quality", scope="runtime",
                                        evidence=[{"ref": png["evidence_ref"]}])])
        self.assertEqual(result["execution_status"], "completed")

    async def test_live_inventory_and_full_resource_body_are_delivered(self):
        bench, result = await self.collect([
            {"operation": "list_tools"},
            {"operation": "read_resource", "arguments": {"name": "diagram.json"}},
        ])
        refs = [r["evidence_ref"] for r in result["read_results"]]
        self.assertIn("fixture-listed-tool", bench.simulation.evidence_text(refs[0]))
        self.assertIn("FULL RESOURCE FIXTURE", bench.simulation.evidence_text(refs[1]))
        with self.assertRaises(VerificationInputError):
            bench.save_items([assessment("runtime_quality", scope="runtime", evidence=[{"ref": refs[0]}])])

    async def test_metadata_and_registered_pin_inventory_do_not_read_credentials(self):
        caps = self.bench.simulation.capabilities()
        board = next(p for p in caps["parts"] if p["part_id"] == "mcu")
        self.assertIn("4", board["pins"])
        self.assertEqual(board["screenshot_support"], "not_probed")
        for mock in self.mocks:
            mock.assert_not_called()

    def test_vcd_validation_does_not_turn_ack_into_waveform(self):
        from hardware_claw.adapters.vcd_evidence import vcd_info
        for text in ("Exported VCD", "", "$timescale 1ns $end\n#0\n0!\n"):
            with self.assertRaises(ValueError):
                vcd_info(text)

    async def test_additional_part_pins_come_from_source_library(self):
        files = dict(self.bench.context["project_files"])
        diagram = json.loads(files["diagram.json"])
        diagram["parts"].append({"id": "probe_logic", "type": "wokwi-logic-analyzer", "attrs": {}})
        files["diagram.json"] = json.dumps(diagram)
        self.bench.context["project_files"] = files
        item = next(p for p in self.bench.simulation.part_inventory() if p["part_id"] == "probe_logic")
        self.assertEqual(item["pins"], ["D0", "D1", "D2", "D3", "D4", "D5", "D6", "D7", "GND"])
