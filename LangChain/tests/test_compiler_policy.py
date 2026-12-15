"""Generic compiler diagnostic mechanics, never production application examples."""
from pathlib import Path
import subprocess
import unittest
import uuid
from unittest.mock import patch

from hardware_claw.adapters.compiler import compiler_env, fingerprint
from hardware_claw.projects.service import ROOT
from hardware_claw.validation.compiler_diagnostics import POLICY, application_errors, lossy_constants
from hardware_claw.stages.generation_finish import compiler_paths


class CompilerPolicyTests(unittest.TestCase):
    def test_only_compiler_proven_application_value_changes_are_promoted(self):
        work = Path("D:/test-build")
        files = {"src/main.cpp": "", "include/layout.h": "", "lib/user/limits.h": ""}
        warning = "conversion from 'int' to 'unsigned char' changes value from '300' to '44' [-Wconversion]"
        text = "\n".join([
            f"src/main.cpp:3:8: warning: {warning}",
            f"src/main.cpp:3:8: warning: {warning}",
            f"{work}/include/layout.h:7: warning: {warning}",
            f"lib/user/limits.h:2:1: warning: {warning}",
            f".pio/libdeps/env/dependency/header.h:1:2: warning: {warning}",
            f"lib/HostInjected/header.h:1:2: warning: {warning}",
            f"D:/elsewhere/src/main.cpp:1:2: warning: {warning}",
            "src/main.cpp:8:4: warning: conversion may alter its value [-Wconversion]",
            "src/main.cpp:9:2: warning: unused variable [-Wunused-variable]",
        ])
        errors = lossy_constants(text, work, files)
        self.assertEqual(len(errors), 3)
        self.assertIn("src/main.cpp:3:8: error: [LOSSY_CONSTANT]", errors[0])
        self.assertIn("include/layout.h:7:1: error:", errors[1])
        self.assertEqual(compiler_paths({"diagnostics": errors}, files),
                         {"src/main.cpp": [3], "include/layout.h": [7], "lib/user/limits.h": [2]})

    def test_windows_absolute_and_backslash_paths_are_scoped(self):
        errors = lossy_constants(
            "D:\\test-build\\src\\entry.c:4:7: warning: overflow in implicit constant conversion [-Woverflow]",
            Path("D:/test-build"), {"src/entry.c": ""})
        self.assertEqual(len(errors), 1)
        self.assertTrue(errors[0].startswith("src/entry.c:4:7: error:"))

    def test_macro_notes_are_linked_to_linked_application_locations_only(self):
        work = Path("D:/test-build")
        files = {"src/entry.cpp": "", "include/config.h": ""}
        text = "\n".join([
            "D:/sdk/include/macros.h:2:14: error: expected unqualified-id before numeric constant",
            " #define EXTERNAL 2",
            "                  ^",
            "src/entry.cpp:18:16: note: in expansion of macro 'EXTERNAL'",
            "./include/config.h:4:3: note: in definition of macro 'WRAP'",
            "D:/other/src/entry.cpp:9:7: note: in expansion of macro 'WRAP'",
            "Compiling second.cpp",
            "src/entry.cpp:40:1: note: in expansion of macro 'UNRELATED'",
            "src/entry.cpp:48:2: warning: some warning",
            "include/config.h:49:2: note: in expansion of macro 'WARNING_ONLY'",
            "D:/test-build/src/entry.cpp:60:4: error: not declared",
            "D:/other/src/entry.cpp:90:1: error: not declared outside the candidate",
        ])
        errors = application_errors(text, work, files)
        self.assertEqual(len(errors), 3)
        self.assertIn("error: [COMPILER_MACRO_CONTEXT]", errors[0])
        self.assertIn("D:/sdk/include/macros.h:2:14: error:", errors[0])
        build = {"application_diagnostics": errors, "diagnostics": text.splitlines()}
        self.assertEqual(compiler_paths(build, files), {"src/entry.cpp": [18, 60], "include/config.h": [4]})
        build["log_tail"] = "Tool Manager: Error: failed package installation"
        self.assertEqual(compiler_paths(build, files), {})

    def test_policy_is_host_owned_and_bound_to_fingerprint(self):
        work = ROOT / "temp/compiler-policy-tests" / uuid.uuid4().hex
        work.mkdir(parents=True)
        with patch.dict("os.environ", {"PLATFORMIO_BUILD_SRC_FLAGS": "unsafe", "PROVIDER_KEY": "not-forwarded"}):
            env = compiler_env(work)
        self.assertEqual(env["PLATFORMIO_BUILD_SRC_FLAGS"], POLICY["build_src_flags"])
        self.assertEqual(env["PLATFORMIO_BUILD_UNFLAGS"], "-w")
        self.assertNotIn("PROVIDER_KEY", env)
        state = {"files": {}, "hardware": {}, "design": None}
        original = fingerprint(state)
        with patch.dict(POLICY, {"id": "different-policy-test-only"}):
            self.assertNotEqual(fingerprint(state), original)

    def test_actual_pinned_gcc_evaluates_multiple_constant_conversions(self):
        compiler = ROOT / "pio/packages/toolchain-xtensa-esp32s3/bin/xtensa-esp32s3-elf-g++.exe"
        if not compiler.is_file():
            self.skipTest("Optional pinned ESP32-S3 GCC is not installed")
        cases = [
            ("#include <stdint.h>\nconst uint8_t count=30*10;\n", True),
            ("#include <stdint.h>\nconst int8_t delta=-129;\n", True),
            ("#include <stdint.h>\nconst uint16_t count=30*10;\n", False),
            ("#include <stdint.h>\nint8_t narrow(int v){return v;}\n", False),
        ]
        work = ROOT / "temp/compiler-policy-tests" / uuid.uuid4().hex
        work.mkdir(parents=True)
        env = compiler_env(work)  # Match firmware builds; do not inherit host GCC paths.
        for source, expected in cases:
            with self.subTest(source=source):
                run = subprocess.run([str(compiler), "-std=c++11", "-Wconversion",
                                      "-fdiagnostics-color=never", "-fsyntax-only",
                                      "-x", "c++", "-"], input=source, text=True,
                                     capture_output=True, timeout=20, env=env)
                self.assertEqual(run.returncode, 0, run.stderr)
                # GCC stdin is named <stdin>, map that registered test unit only.
                text = run.stderr.replace("<stdin>", "src/unit.cpp")
                errors = lossy_constants(text, work, {"src/unit.cpp": source})
                self.assertEqual(bool(errors), expected, run.stderr)
