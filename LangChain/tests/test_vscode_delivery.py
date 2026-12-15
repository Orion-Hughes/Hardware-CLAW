import asyncio
import copy
import hashlib
import json
import os
import sys
import unittest
import uuid
import zipfile
from pathlib import Path
from unittest.mock import patch, Mock

from hardware_claw.projects.service import ProjectService, ProjectError, ROOT, atomic_json
from hardware_claw.adapters.compiler import compile_project, fingerprint, run_process
from hardware_claw.tools.templates import load_template, read_template
from hardware_claw.validation.files import check
from tests.test_projects import DESIGN
from hardware_claw.projects.vscode_delivery import publish_directory
from hardware_claw.projects.gpio_map import build_gpio_map


class VSCodeTests(unittest.IsolatedAsyncioTestCase):
    def test_publish_retries_only_bounded_windows_access_errors(self):
        destination = Mock()
        destination.exists.return_value = False
        error = PermissionError('temporary lock')
        error.winerror = 5
        with patch('hardware_claw.projects.vscode_delivery.os.replace', side_effect=[error, None]) as move, patch('hardware_claw.projects.vscode_delivery.time.sleep') as sleep:
            publish_directory('stage', destination)
            self.assertEqual(move.call_count, 2)
            sleep.assert_called_once_with(0.05)
        with patch('hardware_claw.projects.vscode_delivery.os.replace', side_effect=error) as move, patch('hardware_claw.projects.vscode_delivery.time.sleep'):
            with self.assertRaises(PermissionError):
                publish_directory('stage', destination)
            self.assertEqual(move.call_count, 5)
        destination.exists.return_value = True
        with patch('hardware_claw.projects.vscode_delivery.os.replace') as move, self.assertRaises(ProjectError):
            publish_directory('stage', destination)
        move.assert_not_called()

    def setUp(self):
        self.base = ROOT / "temp/vscode-tests" / uuid.uuid4().hex
        self.p = ProjectService.create("delivery-test", "Build delivery fixture", "vscode", workspace=self.base)
        fixture_pio = self.base / "fixture-pio"
        fixture_pio.write_text("TEST DOUBLE; never executable", encoding="utf-8")
        compiler_path = patch("hardware_claw.adapters.compiler.PIO", fixture_pio)
        compiler_path.start()
        self.addCleanup(compiler_path.stop)
        design = copy.deepcopy(DESIGN)
        design.update(goal="Build delivery fixture", components=[], connections=[], dependencies=[], pin_defines={})
        self.p.update_design(0, design)
        self.p.scaffold(1)
        self.p.write_files(2, {"src/main.cpp": '#include <Arduino.h>\nvoid setup() { Serial.begin(115200); Serial.println("HWCLAW_BOOT"); }\nvoid loop() { delay(100); }\n', "README.md": "Test fixture only"})

    def fake_build(self):
        state = self.p._load()
        attempt = uuid.uuid4().hex
        artifacts = {}
        for name in ("firmware.bin", "firmware.elf"):
            path = self.p.meta / "builds" / attempt / name
            path.parent.mkdir(parents=True, exist_ok=True)
            blob = ("TEST_DOUBLE_ONLY:" + name).encode()
            path.write_bytes(blob)
            artifacts[name] = {"sha256": hashlib.sha256(blob).hexdigest(), "path": str(path)}
        atomic_json(self.p.meta / "build.json", {"version": state["version"], "source_sha256": fingerprint(state),
                    "verdict": "pass", "attempt": attempt, "artifacts": artifacts})

    def test_templates_read_only_ids(self):
        self.assertEqual(load_template.invoke({"template_id": "../DS_Api.txt"})["error_code"], "NOT_FOUND")
        self.assertIn("sha256", load_template.invoke({"template_id": "esp32s3_vscode"})["data"])
        with self.assertRaises(ProjectError):
            self.p.write_files(3, {"../../LangChain/templates/esp32s3_vscode.json": "bad"})

    def test_serial_auto_added_and_missing_rejected(self):
        self.assertEqual(self.p.check_files()["verdict"], "pass")
        diagram = json.loads(self.p.read_file("diagram.json")["content"])
        diagram["connections"] = [e for e in diagram["connections"] if "$serialMonitor" not in str(e)]
        with self.assertRaises(ProjectError) as caught:
            self.p.write_files(3, {"diagram.json": json.dumps(diagram)})
        self.assertEqual(caught.exception.code, "HOST_OWNED_FILE")
        with self.p.locked():
            state = self.p._load()
            state["files"]["diagram.json"] = json.dumps(diagram)
            self.assertIn("SERIAL_CONNECTION_REQUIRED", [e["code"] for e in check(state)["issues"]])

    def test_scaffold_makes_canvas_rotation_explicit_for_all_parts(self):
        from hardware_claw.projects.scaffold import render
        state = self.p._load()
        info = copy.deepcopy(next(iter(state['hardware'].values())))
        # Mechanism fixture: distinct layout positions must not rotate parts.
        state['hardware']['peripheral_fixture'] = info
        parts = json.loads(render(state)['diagram.json'])['parts']
        self.assertEqual([p['rotate'] for p in parts], [0, 0])
        self.assertNotEqual(parts[0]['top'], parts[1]['top'])
        self.assertNotIn('rotate', parts[1]['attrs'])

    def test_fixed_config_and_serial_conflict(self):
        bad_config = self.p.read_file("platformio.ini")["content"] + "extra_scripts = bad.py\n"
        with self.assertRaises(ProjectError) as caught:
            self.p.write_files(3, {"platformio.ini": bad_config})
        self.assertEqual(caught.exception.code, "HOST_OWNED_FILE")
        with self.p.locked():
            state = self.p._load()
            state["files"]["platformio.ini"] = bad_config
            self.assertEqual(check(state)["verdict"], "fail")
        bad = copy.deepcopy(DESIGN)
        bad["connections"].append({"a": "mcu:TX", "b": "$serialMonitor:TX"})
        with self.assertRaises(ProjectError):
            self.p.update_design(3, bad)

    def test_observation_accepts_fixed_macro_but_not_ambiguous_baud(self):
        state = self.p._load()
        source = state["files"]["src/main.cpp"].replace("Serial.begin(115200)", "Serial.begin(BAUD)")
        for prefix, expected in (
            ("#define BAUD 115200\n", "pass"),
            ("#define BAUD 9600\n", "fail"),
            ("#if 0\n#define BAUD 115200\n#endif\n", "fail"),
            ("#define BAUD 115200\n#undef BAUD\n", "fail"),
        ):
            with self.subTest(prefix=prefix):
                state["files"]["src/main.cpp"] = prefix + source
                self.assertEqual(check(state)["verdict"], expected)

    def test_export_requires_real_build_record(self):
        self.p.check_files()
        with self.assertRaises(ProjectError) as caught:
            self.p.export(3)
        self.assertEqual(caught.exception.code, "BUILD_REQUIRED")

    def test_base_driver_can_be_in_a_module_but_only_auxiliary_headers_are_optional(self):
        state = self.p._load()
        profile = state["hardware"]["mcu"]["profile"]["driver_profile"]
        profile["headers"] = ["MainDriver.h", "Helper.h"]
        profile["dependencies"] = [{"resolution": "local_bundle", "bundle_manifest_ref": "fixture-bundle"}]
        bundle = {"install": {"destination": "lib/fixture"}, "manifest_ref": "fixture-bundle",
                  "files": [{"path": "src/MainDriver.h", "role": "header"},
                            {"path": "src/Helper.h", "role": "optional_header"}]}
        with patch("hardware_claw.catalog.driver_bundles.project_driver_bundles", return_value=[bundle]):
            self.assertEqual([i["code"] for i in check(state)["issues"]], ["MISSING_INCLUDE"])
            state["files"]["src/display.cpp"] = '#include <MainDriver.h>\n'
            self.assertEqual(check(state)["verdict"], "pass")

    def test_portable_export_and_stale_invalidation(self):
        self.p.check_files()
        self.fake_build()
        exported = self.p.export(3)
        with zipfile.ZipFile(exported["archive"]) as z:
            self.assertIn("firmware/firmware.bin", z.namelist())
            self.assertIn(".vscode/extensions.json", z.namelist())
            self.assertNotIn(b"D:/", z.read("wokwi.toml"))
        self.assertEqual(self.p.delivery()["delivery_status"], "ready_for_vscode")
        self.p.write_files(3, {"README.md": "new revision"})
        self.assertEqual(self.p.delivery()["delivery_status"], "incomplete")
        self.assertEqual(self.p.get()["build"], "not_run")

    def test_host_handoff_is_snapshot_bound_and_not_acceptance(self):
        self.p.check_files()
        self.fake_build()
        state = self.p._load()
        result = self.p.export(3)
        with zipfile.ZipFile(result["archive"]) as z:
            manifest = json.loads(z.read("_hwclaw_manifest.json"))
            self.assertEqual(manifest["schema_version"], 3)
            self.assertEqual(manifest["version"], state["version"])
            self.assertEqual(manifest["source_sha256"], fingerprint(state))
            self.assertEqual(manifest["simulation"], "not_run")
            self.assertEqual(manifest["behavior"], "not_run")
            handoff = manifest["handoff"]
            for name, checksum in manifest["files"].items():
                self.assertEqual(hashlib.sha256(z.read(name)).hexdigest(), checksum, name)
            for key, name in handoff.items():
                if key.endswith("_ref"):
                    self.assertIn(name, manifest["files"])
            self.assertEqual(handoff["producer"], "host_program")
            self.assertEqual(handoff["target"]["profile"]["flash_size"], "8MB")
            self.assertFalse(handoff["target"]["profile"]["psram_enabled"])
            self.assertEqual(handoff["target"]["settings"]["board"], "esp32-s3-devkitc-1")
            self.assertEqual(handoff["behavior_description"]["completeness"], "not_checked")
            self.assertEqual(handoff["behavior_description"]["authority"],
                             "agent2_implementation_claim_not_acceptance_criteria")
            requirement = json.loads(z.read(handoff["requirements_ref"]))
            self.assertEqual(requirement["requirements"], state["requirements"])
            self.assertIn("not_complete_conversation", requirement["scope"])
            gpio = json.loads(z.read(handoff["gpio_map_ref"]))
            self.assertEqual(gpio, build_gpio_map(state))
            report = json.loads(z.read(handoff["build_ref"]))
            self.assertEqual(report["log"]["status"], "unavailable")
            self.assertTrue(any("BUILD_LOG_UNAVAILABLE" in gap for gap in handoff["gaps"]))
            self.assertNotIn("path", report["artifacts"]["firmware.bin"])
            self.assertEqual(json.loads(z.read(handoff["static_check_ref"])), self.p.check_files())
            self.assertIn("8MB", z.read("OPEN_IN_VSCODE.md").decode())
            self.assertNotIn("4MB", z.read("OPEN_IN_VSCODE.md").decode())
        # The artifacts are export-only: the source revision is not silently changed.
        self.assertEqual(self.p._load(), state)
        self.assertEqual(self.p.export(3)["sha256"], result["sha256"])

    def test_handoff_reflects_different_component_configuration(self):
        revision = self.p.update_design(3, copy.deepcopy(DESIGN))["version"]
        revision = self.p.scaffold(revision)["version"]
        # Software fixture supplies the declarations required by its new design.
        source = "#include <DHTesp.h>\nconstexpr int DHT_PIN = 4;\n" + self.p.read_file("src/main.cpp")["content"]
        revision = self.p.write_files(revision, {"src/main.cpp": source})["version"]
        self.assertEqual(self.p.check_files()["verdict"], "pass")
        self.fake_build()
        result = self.p.export(revision)
        with zipfile.ZipFile(result["archive"]) as z:
            info = json.loads(z.read("_hwclaw/hardware.json"))
            self.assertEqual({i["instance_id"] for i in info["instances"]}, {"mcu", "dht"})
            self.assertEqual(json.loads(z.read("_hwclaw/design.json")), self.p._load()["design"])
            gpio = json.loads(z.read("_hwclaw/gpio-map.json"))
            self.assertTrue(any(r["gpio"] == 4 for r in gpio["rows"]))
            self.assertEqual(gpio, build_gpio_map(self.p._load()))

    def test_retained_log_export_and_integrity(self):
        self.p.check_files()
        self.fake_build()
        report_path = self.p.meta / "build.json"
        report = json.loads(report_path.read_text("utf-8"))
        content = b"TEST DOUBLE build log; not compilation evidence\n"
        retained = self.p.meta / "builds" / report["attempt"] / "build.log"
        retained.write_bytes(content)
        report["log_sha256"] = hashlib.sha256(content).hexdigest()
        atomic_json(report_path, report)
        result = self.p.export(3)
        with zipfile.ZipFile(result["archive"]) as z:
            self.assertEqual(z.read("_hwclaw/build.log"), content)
            build = json.loads(z.read("_hwclaw/build.json"))
            self.assertEqual(build["log"]["sha256"], report["log_sha256"])
            self.assertEqual(build["log"]["status"], "retained")
        retained.write_bytes(b"tampered")
        with self.assertRaises(ProjectError) as caught:
            self.p.export(3)
        self.assertEqual(caught.exception.code, "BUILD_LOG_CHANGED")
        retained.unlink()
        with self.assertRaises(ProjectError) as caught:
            self.p.export(3)
        self.assertEqual(caught.exception.code, "BUILD_LOG_CHANGED")

    def test_model_cannot_spoof_delivery_metadata(self):
        for name in ("_hwclaw/build.json", "_HWCLAW/build.json", "_hwclaw",
                     "firmware/firmware.txt", "Firmware",
                     "_HWCLAW_MANIFEST.json", "OPEN_IN_VSCODE.md"):
            with self.subTest(name=name), self.assertRaises(ProjectError) as caught:
                self.p.write_files(3, {name: "not host evidence"})
            self.assertEqual(caught.exception.code, "RESERVED_FILE")
        self.assertEqual(self.p.get()["version"], 3)

    def test_modified_handoff_invalidates_export(self):
        self.p.check_files()
        self.fake_build()
        result = self.p.export(3)
        (Path(result["simulation_folder"]) / "_hwclaw/gpio-map.json").write_text("{}", encoding="utf-8")
        self.assertEqual(self.p.delivery()["delivery_status"], "incomplete")
        with self.assertRaises(ProjectError) as caught:
            self.p.export(3)
        self.assertEqual(caught.exception.code, "EXPORT_CONFLICT")

    def test_tampered_firmware_and_folder_not_delivered(self):
        self.p.check_files()
        self.fake_build()
        result = self.p.export(3)
        from pathlib import Path
        (Path(result["simulation_folder"]) / "firmware/firmware.bin").write_bytes(b"tampered")
        self.assertEqual(self.p.delivery()["delivery_status"], "incomplete")
        with self.assertRaises(ProjectError):
            self.p.export(3)

    async def test_failed_compile_does_not_reuse_previous_artifacts(self):
        self.p.check_files()
        self.fake_build()
        async def fail_compile(command, cwd, env, log, timeout):
            log.write_text("error: injected failure", encoding="utf-8")
            return "fail", 1
        with patch("hardware_claw.adapters.compiler.run_process", side_effect=fail_compile):
            result = await compile_project(self.p, 3)
        self.assertEqual(result["verdict"], "fail")
        self.assertEqual(result["artifacts"], {})
        retained = self.p.meta / "builds" / result["attempt"] / "build.log"
        self.assertEqual(retained.read_text("utf-8"), "error: injected failure")
        self.assertEqual(hashlib.sha256(retained.read_bytes()).hexdigest(), result["log_sha256"])
        with self.assertRaises(ProjectError):
            self.p.export(3)
        with self.assertRaises(ProjectError) as caught:
            await compile_project(self.p, 3)
        self.assertEqual(caught.exception.code, "NO_PROGRESS")

    async def test_successful_compiler_adapter_retains_log_for_handoff(self):
        self.p.check_files()
        async def build_double(command, cwd, env, log, timeout):
            outputs = cwd / ".pio/build/esp32s3"
            outputs.mkdir(parents=True)
            for name in ("firmware.bin", "firmware.elf"):
                (outputs / name).write_bytes(b"TEST DOUBLE: not executable firmware")
            log.write_text("TEST DOUBLE: compiler adapter software test only", encoding="utf-8")
            return "pass", 0
        with patch("hardware_claw.adapters.compiler.run_process", side_effect=build_double), \
             patch("hardware_claw.deployment.images.capture_images",
                   return_value={"status": "unavailable", "error_code": "TEST_DOUBLE_ONLY"}):
            report = await compile_project(self.p, 3)
        self.assertEqual(report["verdict"], "pass")
        result = self.p.export(3)
        with zipfile.ZipFile(result["archive"]) as z:
            self.assertEqual(hashlib.sha256(z.read("_hwclaw/build.log")).hexdigest(), report["log_sha256"])
            exported = json.loads(z.read("_hwclaw/build.json"))
            self.assertEqual(exported["log"]["status"], "retained")
            self.assertEqual(exported["compiler_policy"], report["compiler_policy"])
            self.assertEqual(exported["quality_errors"], [])

    async def test_zero_exit_lossy_constant_is_rejected_without_export_or_log_rewrite(self):
        self.p.check_files()
        warning = ("src/main.cpp:4:8: warning: conversion from 'int' to 'unsigned char' "
                   "changes value from '300' to '44' [-Wconversion]\n")
        async def compiler_double(command, cwd, env, log, timeout):
            self.assertIn("-Wconversion", env["PLATFORMIO_BUILD_SRC_FLAGS"])
            self.assertEqual(env["PLATFORMIO_BUILD_UNFLAGS"], "-w")
            outputs = cwd / ".pio/build/esp32s3"
            outputs.mkdir(parents=True)
            for name in ("firmware.bin", "firmware.elf"):
                (outputs / name).write_bytes(b"TEST DOUBLE; never runnable")
            log.write_text(warning, encoding="utf8")
            return "pass", 0
        with patch("hardware_claw.adapters.compiler.run_process", side_effect=compiler_double):
            report = await compile_project(self.p, 3)
        self.assertEqual(report["exit_code"], 0)
        self.assertEqual(report["verdict"], "fail")
        self.assertEqual(report["artifacts"], {})
        self.assertIn("[LOSSY_CONSTANT]", report["diagnostics"][0])
        retained = self.p.meta / "builds" / report["attempt"] / "build.log"
        self.assertEqual(retained.read_text("utf8"), warning)
        with self.assertRaises(ProjectError):
            self.p.export(3)

    async def test_compile_requires_check_and_version(self):
        with self.assertRaises(ProjectError):
            await compile_project(self.p, 3)
        self.p.check_files()
        with self.assertRaises(ProjectError):
            await compile_project(self.p, 1)

    def test_build_workspace_length_does_not_grow_with_project_name(self):
        from hardware_claw.adapters.compiler import build_workspace
        short = build_workspace("a", "f" * 32)
        long = build_workspace("a" * 96, "f" * 32)
        self.assertEqual(len(str(short)), len(str(long)))
        self.assertNotEqual(short, long)
        self.assertEqual(len(long.parent.name), 12)
        self.assertEqual(long.name, "f" * 32)

    async def test_timeout_and_cancel_kill_process(self):
        marker = self.base / "should-not-exist.txt"
        # Real subprocess fixture, no API. A child tries to write after the parent is killed.
        child = "import time,pathlib; time.sleep(2); pathlib.Path(" + repr(str(marker)) + ").write_text('leaked')"
        parent = "import subprocess,sys,time; subprocess.Popen([sys.executable,'-B','-c'," + repr(child) + "]); print('spawned',flush=True); time.sleep(30)"
        log = self.base / "timeout.log"
        result = await run_process([sys.executable, "-B", "-c", parent], self.base, os.environ.copy(), log, 0.6)
        self.assertEqual(result[0], "timeout")
        task = asyncio.create_task(run_process([sys.executable, "-B", "-c", parent], self.base, os.environ.copy(), self.base / "cancel.log", 30))
        await asyncio.sleep(0.6)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await asyncio.sleep(2.1)
        self.assertFalse(marker.exists(), "Child process survived timeout/cancellation")


if __name__ == "__main__":
    unittest.main()
