"""Mechanism tests, not firmware qualification."""
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from hardware_claw.adapters import controller_runner as runner
from hardware_claw.coordinator.store import WorkflowError
from hardware_claw.stages.controller_review import HEADER, comparisons
from hardware_claw.stages.project_review_records import check_runtime_evidence
from hardware_claw.stages.verification_cases import VerificationInputError
from hardware_claw.tools.project_review_tools import make_project_review_tools
from tests import test_project_review as fixture


FILES = {"src/x.h": "int step(unsigned t);", "src/x.cpp": "int step(unsigned t){return t>=10;}"}


class RunnerTests(unittest.TestCase):
    def test_only_snapshot_cpp_units(self):
        self.assertEqual(runner.sources({**FILES, "src/../x.h": "", "/etc/x.h": "", "README.md": ""}), FILES)
        with self.assertRaises(ValueError):
            runner.run_controller(FILES, "#include <x.h>", ["-o"])
        with self.assertRaises(ValueError):
            runner.run_controller(FILES, "int main(){}")
        with patch.object(runner.subprocess, "run", side_effect=OSError):
            self.assertEqual(runner.run_controller(FILES, "#include <x.h>")["status"], "unavailable")

    def test_invalid_results_cannot_grade(self):
        data = dict(status="completed", output="HW_CHECK\tB1\tedge\t1\t0\n", truncated=False)
        self.assertEqual(comparisons(data, ["B1"])["B1"][0]["actual"], 1)
        for update in ({"truncated": True}, {"output": "PASS"}, {"status": "timeout"},
                       {"status": "runtime_error"}, {"status": "compile_error"}):
            self.assertFalse(comparisons(data | update, ["B1"]))
        self.assertFalse(comparisons(data, ["B2"]))
        self.assertFalse(comparisons(data | {"output": "HW_SETUP\tB1\tentry\t0\n" + data["output"]}, ["B1"]))

    def test_real_isolation_when_installed(self):
        if not runner.capabilities(FILES)["available"]:
            self.skipTest("Optional isolated Linux toolchain not installed")
        def run(body):
            return runner.run_controller(FILES, '#include <x.h>\n#include <cstdio>\n#include <cstdlib>\n'
                                         '#include <unistd.h>\nint main(){' + body + '}', ["src/x.cpp"])
        ok = run('if(getenv("HOME") || access("/mnt",0)==0 || access("/etc/passwd",0)==0 || '
                 'fopen("/file","w")) return 1; printf("%d,%d",step(9),step(10));')
        self.assertEqual((ok["status"], ok["output"]), ("completed", "0,1"), ok)
        self.assertEqual(ok["headers"], ["src/x.h"])
        skipped = runner.run_controller(FILES, "#if 0\n#include <x.h>\n#endif\nint main(){}", ["src/x.cpp"])
        self.assertEqual(skipped["status"], "compile_error")
        clock = runner.run_controller(FILES, HEADER + '''#include <x.h>
int main() {
    uint32_t t = 0xfffffffeu;
    int calls = 0;
    hw_hold(t, 3, [&](uint32_t){ ++calls; });
    hw_require("B1", "wrap", t == 1 && calls == 4);
    hw_check("B1", "first", hw_first(t, 9, [](uint32_t at){return step(at);}), 9);
    hw_check("B1", "immediate", hw_first(t, 0, [](uint32_t at){return step(at);}), 0);
    hw_check("B1", "timeout", hw_first(t, 5, [](uint32_t){return false;}), -1);
}''', ["src/x.cpp"])
        self.assertEqual([v["actual"] for v in comparisons(clock, ["B1"]).get("B1", [])], [9, 0, -1], clock)
        self.assertEqual(run("bad source;")["status"], "compile_error")
        self.assertEqual(run("fork();")["status"], "runtime_error")
        self.assertEqual(run("while(true){}")["status"], "timeout")
        self.assertTrue(run('for(int i=0;i<20000;i++)putchar(65);')["truncated"])


class BindingTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.ReviewTests.asyncSetUp
    asyncTearDown = fixture.ReviewTests.asyncTearDown
    bench = fixture.ReviewTests.bench

    async def test_changing_prose_cannot_resubmit_conflicting_measurements_indefinitely(self):
        bench = self.bench(register=False)
        bench.controller.__dict__["capabilities"] = {"available": True}
        bench.context["project_files"].update(FILES)
        bench.save_behaviors([fixture.BEHAVIOR | {"observable": "controller"}])
        tools = {t.name: t for t in make_project_review_tools(bench, SimpleNamespace(events=[]))}
        result = dict(status="completed", output="HW_CHECK\tB1\tvalue\t12\t10\n", truncated=False)
        with patch.object(runner, "worker", return_value=result):
            bench.controller.run(["B1"], "#include <x.h>")
        row = fixture.assessment("runtime_quality", scope="runtime", controller_test_id="C1", evidence=[])
        for n in range(3):
            resp = tools["save_review_items"].invoke({"items": [row | {"actual": str(n)}]})
            self.assertIn("12", str(resp["issues"]))
            self.assertIn("unverified", resp["next_action"])
        with self.assertRaises(WorkflowError) as error:
            tools["save_review_items"].invoke({"items": [row | {"actual": "another version"}]})
        self.assertEqual(error.exception.code, "REVIEW_NO_PROGRESS")
        self.assertFalse(bench.items)

    async def test_scope_verdict_and_evidence_integrity(self):
        bench = self.bench(register=False)
        project = SimpleNamespace(meta=bench.folder)
        bench.folder = project.meta / "reviews" / "fixture"
        bench.folder.mkdir(parents=True)
        bench.controller.__dict__["capabilities"] = {"available": True}
        bench.context["project_files"].update(FILES)
        bench.save_behaviors([fixture.BEHAVIOR | {"observable": "controller"}])
        bench.read_many([{"ref": "file:src/main.cpp"}])
        tools = {t.name: t for t in make_project_review_tools(bench, SimpleNamespace(events=[]))}
        result = dict(status="completed", output="HW_CHECK\tB1\tedge\t1\t1\n", truncated=False)
        with patch.object(runner, "worker", return_value=result):
            resp = tools["run_controller_test"].invoke({"behavior_ids": ["B1"], "harness": "#include <x.h>"})
        self.assertEqual(resp["data"]["matches"], {"B1": "pass"})
        items = fixture.full_items()
        items[4] = fixture.assessment("runtime_quality", scope="runtime", controller_test_id="C1", evidence=[])
        for patch_item in ({"verdict": "fail", "severity": "major", "next_action": "collect_evidence",
                            "recommendation": "check"}, {"controller_test_id": "C2"}, {"observation_basis": None},
                           {"experiment_observation_id": "1"*32}):
            with self.assertRaises(VerificationInputError):
                bench.save_items([items[4] | patch_item])
        try:
            bench.save_items(items)
        except VerificationInputError as exc:
            self.fail(str(exc.issues))
        self.assertEqual(bench.check()["functional_verdict"], "unverified")
        self.assertFalse(bench.check()["execution_performed"])
        bench.save_behaviors([fixture.BEHAVIOR])
        with self.assertRaises(VerificationInputError):
            bench.save_items([items[4] | {"behavior_ids": ["B2"]}])
        with self.assertRaises(ValueError):
            bench.controller.run(["B2"], "#include <x.h>")
        record = dict(items=list(bench.items.values()), controller_tests=bench.controller.tests,
                      run_id=bench.folder.name, project_identity=bench.context["project_identity"])
        check_runtime_evidence(project, record)
        (bench.folder / "controller/C1.json").write_text("{}", "utf8")
        self.assertTrue(any("控制实验" in error for error in bench.check()["errors"]))
        with self.assertRaises(WorkflowError):
            check_runtime_evidence(project, record)
