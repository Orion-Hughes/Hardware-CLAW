"""Compile actual bundle plus pinned upstream GFX; only Arduino IO is stubbed."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import unittest
import uuid

ROOT = Path(__file__).resolve().parents[2]
KNOWLEDGE = ROOT / "LangChain/knowledge"


class GraphicsRuntimeTests(unittest.TestCase):
    def test_actual_gfx_native_pixel_and_error_contracts(self):
        compiler = shutil.which("g++") or shutil.which("clang++")
        if not compiler:
            self.skipTest("Native C++ compiler required; not a firmware acceptance test")
        fixture = Path(__file__).parent / "fixtures/graphics_host"
        output = ROOT / "temp/graphics-native-tests" / uuid.uuid4().hex
        output.mkdir(parents=True)
        binary = output / ("probe.exe" if os.name == "nt" else "probe")
        upstream = KNOWLEDGE / "upstream/drivers/Adafruit-GFX-Library"
        library = KNOWLEDGE / "drivers/HwClawGraphics"
        bundle = library / "src"
        snippets = [
            block for file in sorted((library / "components").glob("*.md"))
            for block in re.findall(r"^```cpp\n(.*?)^```", file.read_text("utf8"), re.M | re.S)
        ]
        (output / "documented_components.h").write_text("\n".join(snippets), "utf8")
        command = [compiler, "-std=c++11", "-DARDUINO=100", "-DHWCLAW_TEST_COMPONENT_DOCS", "-O2", "-Wall", "-Wextra",
                   "-I" + str(fixture), "-I" + str(upstream), "-I" + str(bundle), "-I" + str(output),
                   str(fixture / "probe.cpp"), str(upstream / "Adafruit_GFX.cpp"),
                   str(bundle / "HwClawGraphics.cpp"), "-o", str(binary)]
        if os.name == "nt" and Path(compiler).stem.lower() == "g++":
            # Run the native test executable without requiring MinGW runtime DLLs
            # in the generated probe's directory. Does not affect target firmware.
            command.insert(1, "-static")
        compiled = subprocess.run(command, capture_output=True, text=True, timeout=90)
        self.assertEqual(compiled.returncode, 0, compiled.stdout + compiled.stderr)
        result = subprocess.run([str(binary), str(output)], capture_output=True,
                                text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("PASS: upstream GFX pixel oracle", result.stdout)
        self.assertIn("[HwClawGraphics] error=target_bounds", result.stdout)
