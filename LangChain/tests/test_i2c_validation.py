import copy
import tempfile
import unittest
from pathlib import Path

from hardware_claw.catalog import KnowledgeCatalog
from hardware_claw.projects.service import ProjectService, ROOT
from hardware_claw.tools.project_tools import make_project_tools
from hardware_claw.validation.i2c import address_issues


BOARD = "esp32_s3_devkitc1_n32r16v"


def design(*parts):
    """Parts: instance, catalog ID, SDA, SCL, optional address-select endpoint."""
    components, connections = [], []
    for name, hardware_id, sda, scl, select in parts:
        components.append({"instance_id": name, "hardware_id": hardware_id})
        vcc, rail = ("5V", "5V") if hardware_id == "ds1307" else ("VCC", "3V3.1")
        wiring = [(f"{name}:SDA", sda), (f"{name}:SCL", scl),
                  (f"{name}:{vcc}", f"mcu:{rail}"), (f"{name}:GND", "mcu:GND.1")]
        if select:
            wiring.append((f"{name}:AD0", select))
        connections.extend({"a": a, "b": b} for a, b in wiring)
    return {
        "goal": "Read I²C devices", "simulation_only": True, "board_id": BOARD,
        "components": components, "connections": connections, "dependencies": [], "assumptions": [],
    }


def imu(select=None, sda="mcu:8", scl="mcu:9"):
    return ("motion", "mpu6050", sda, scl, select)


RTC = ("clock", "ds1307", "mcu:8", "mcu:9", None)
PRESSURE = ("air", "bmp180", "mcu:8", "mcu:9", None)


class I2CValidationTests(unittest.TestCase):
    def setUp(self):
        temp_root = ROOT / "temp"
        temp_root.mkdir(exist_ok=True)
        workspace = tempfile.TemporaryDirectory(prefix="i2c-validation-", dir=temp_root)
        self.addCleanup(workspace.cleanup)
        self.project = ProjectService.create("bus fixtures", "Check I²C nets", workspace=Path(workspace.name))
        self.update = next(tool for tool in make_project_tools(self.project) if tool.name == "update_project_design")

    def submit(self, value, version=0):
        return self.update.invoke({"expected_version": version, "design": value})

    def test_conflict_is_an_actionable_tool_error_and_preserves_saved_design(self):
        self.assertEqual(self.submit(design(RTC))["execution_status"], "ok")
        result = self.submit(design(RTC, imu()), version=1)
        self.assertEqual(result["error_code"], "I2C_ADDRESS_CONFLICT")
        for text in ("clock", "motion", "mcu:8", "mcu:9", "0x68", "motion:AD0", "0x69", "此次未保存"):
            self.assertIn(text, result["summary"])
        state = self.project.get()
        self.assertEqual(state["version"], 1)
        self.assertEqual([c["instance_id"] for c in state["design"]["components"]], ["clock"])
        self.assertEqual(self.submit(design(RTC, imu("mcu:3V3.2")), version=1)["execution_status"], "ok")

    def test_distinct_addresses_can_share_nets(self):
        self.assertEqual(self.submit(design(RTC, PRESSURE))["execution_status"], "ok")

    def test_same_address_on_independent_nets_is_allowed(self):
        self.assertEqual(self.submit(design(RTC, imu(sda="mcu:10", scl="mcu:11")))["execution_status"], "ok")

    def test_address_conflict_through_daisy_chain_and_same_model_instances(self):
        # No direct MCU edges for the second instance, and a different 7-bit address.
        result = self.submit(design(PRESSURE, ("other", "bmp180", "air:SDA", "air:SCL", None)))
        self.assertEqual(result["error_code"], "I2C_ADDRESS_CONFLICT")
        self.assertIn("0x77", result["summary"])

    def test_ground_select_keeps_default_and_unknown_select_is_not_guessed(self):
        result = self.submit(design(RTC, imu("mcu:GND.2")))
        self.assertEqual(result["error_code"], "I2C_ADDRESS_CONFLICT")
        result = self.submit(design(RTC, imu("mcu:10")))
        self.assertEqual(result["error_code"], "I2C_ADDRESS_UNRESOLVED")

    def test_optional_metadata_only_for_known_devices(self):
        board, rtc = (KnowledgeCatalog().get(ident) for ident in (BOARD, "ds1307"))
        unknown = copy.deepcopy(rtc)
        unknown["profile"]["simulation"].pop("i2c")
        self.assertEqual(address_issues({"mcu": board, "clock": rtc, "other": unknown}, [
            ("clock:SDA", "mcu:8"), ("clock:SCL", "mcu:9"),
            ("other:SDA", "mcu:8"), ("other:SCL", "mcu:9"),
        ]), [])

    def test_all_currently_generatable_i2c_cards_have_address_metadata(self):
        catalog = KnowledgeCatalog()
        offset = 0
        checked = []
        while offset is not None:
            page = catalog.search(limit=30, offset=offset)
            for item in page["items"]:
                # Board cards advertise controller interfaces, not peripheral addresses.
                if item["kind"] == "board" or item["generation_status"] != "documented_not_tested":
                    continue
                profile = catalog.get(item["id"])["profile"]
                if "I2C" in profile["selection"]["interfaces"]:
                    self.assertIn("i2c", profile["simulation"], item["id"])
                    checked.append(item["id"])
            offset = page["next_offset"]
        self.assertTrue(checked)
