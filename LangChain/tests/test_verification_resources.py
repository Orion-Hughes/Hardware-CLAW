"""Generic delivery-protocol fixtures, not firmware templates or hardware verdicts."""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from hardware_claw.projects.service import ROOT
from hardware_claw.stages.verification_resources import VerificationResources


class ResourceTests(unittest.TestCase):
    def setUp(self):
        base = ROOT / "temp/verification-resource-tests"
        base.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=base)
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)
        self.context = {"project_files": {"source.cpp": "\n".join(f"line {i}" for i in range(1, 11))},
                        "documents": {"spec.md": {"text": "first\nsecond\nthird"}},
                        "input_checks": {"execution_ready": False},
                        "io_map": {"wiring": {"rows": []}}}
        self.before = copy.deepcopy(self.context)
        self.cases = {}
        self.reader = VerificationResources(self.context, self.folder, self.cases)

    def test_batch_keeps_success_when_a_different_ref_fails(self):
        result = self.reader.read_many([{"ref": "source.cpp"}, {"ref": "missing"}, {"ref": "spec.md"}])
        self.assertEqual([r["status"] for r in result["items"]], ["read", "error", "read"])
        self.assertEqual(result["items"][1]["error_code"], "UNKNOWN_RESOURCE")
        self.assertFalse(result["resources_complete"])
        self.assertEqual(self.reader.read_refs, {"file:source.cpp", "spec.md"})
        self.assertEqual(self.context, self.before)
        self.assertTrue((self.folder / "resource-reads.json").is_file())

    def test_duplicate_refs_and_aliases_do_not_repeat_text(self):
        result = self.reader.read_many([{"ref": "source.cpp"}, {"ref": "file:source.cpp"}])
        self.assertEqual(result["items"][1]["status"], "already_read")
        self.assertIsNone(result["items"][1]["text"])
        self.assertTrue(result["resources_complete"])
        self.assertEqual(result["text_characters"], len(result["items"][0]["text"]))
        reread = self.reader.read("file:source.cpp", reread=True)
        self.assertEqual(reread["text"], result["items"][0]["text"])

    def test_overlap_skips_delivered_prefix_and_exposes_continuation(self):
        first = self.reader.read("source.cpp", start_line=1, max_lines=3)
        second = self.reader.read("source.cpp", start_line=2, max_lines=5)
        self.assertEqual((second["start_line"], second["end_line"]), (4, 6))
        self.assertEqual(second["next_read"]["start_line"], 7)
        self.assertEqual(first["delivered_ranges"], [[1, 3]])
        self.assertEqual(first["text"], "line 1\nline 2\nline 3")
        self.assertEqual(second["text"], "line 4\nline 5\nline 6")

    def test_explicit_reread_continuation_does_not_skip_previously_delivered_pages(self):
        original = self.reader.read("source.cpp")["text"]
        page = self.reader.read("source.cpp", max_lines=3, reread=True)
        chunks = [page["text"]]
        while page["next_read"]:
            self.assertTrue(page["next_read"]["reread"])
            page = self.reader.read(**page["next_read"])
            chunks.append(page["text"])
        self.assertEqual("\n".join(chunks), original)

    def test_non_contiguous_prior_ranges_are_not_silently_skipped(self):
        self.reader.read("source.cpp", start_line=4, max_lines=2)
        result = self.reader.read("source.cpp", start_line=1, max_lines=8)
        self.assertEqual((result["start_line"], result["end_line"]), (1, 3))
        self.assertEqual(result["next_read"]["start_line"], 6)
        last = self.reader.read(**result["next_read"])
        self.assertEqual((last["start_line"], last["end_line"]), (6, 10))
        self.assertIsNone(last["next_read"])

    def test_batch_character_cap_defers_without_marking_undelivered_content(self):
        self.context["project_files"] = {f"{i}.cpp": "x" * 11999 for i in range(3)}
        result = self.reader.read_many([{"ref": f"{i}.cpp"} for i in range(3)])
        self.assertLessEqual(result["text_characters"], 24000)
        self.assertEqual([r["status"] for r in result["items"]], ["read", "read", "deferred"])
        self.assertNotIn("file:2.cpp", self.reader.read_refs)
        self.assertEqual(self.reader.delivered["file:2.cpp"]["ranges"], [])
        continuation = self.reader.read(**result["items"][2]["next_read"])
        self.assertEqual(continuation["text"], "x" * 11999)
        self.assertIn("file:2.cpp", self.reader.read_refs)

    def test_long_lines_error_without_truncating_other_resources(self):
        self.context["project_files"]["large.cpp"] = "x" * 12001
        result = self.reader.read_many([{"ref": "large.cpp"}, {"ref": "source.cpp"}])
        self.assertEqual(result["items"][0]["error_code"], "RESOURCE_LINE_TOO_LONG")
        self.assertEqual(result["items"][1]["status"], "read")
        self.assertNotIn("file:large.cpp", self.reader.read_refs)

    def test_changed_case_content_invalidates_old_delivery_ranges(self):
        self.cases["T1"] = {"reason": "before"}
        first = self.reader.read("case:T1")
        self.cases["T1"] = {"reason": "after"}
        second = self.reader.read("case:T1")
        self.assertEqual(second["status"], "read")
        self.assertNotEqual(first["sha256"], second["sha256"])
        self.assertIn("after", second["text"])

    def test_registered_reports_and_empty_files_are_explicit(self):
        self.context["project_files"]["empty.cpp"] = ""
        self.reader.report_providers["report:overview"] = lambda: {"source_lines": ["requirement"]}
        result = self.reader.read_many([{"ref": "report:wiring"}, {"ref": "report:readiness"},
                                       {"ref": "report:overview"}, {"ref": "empty.cpp"}])
        self.assertTrue(result["resources_complete"])
        self.assertTrue(all(r["status"] == "read" for r in result["items"]))
        self.assertEqual(json.loads(result["items"][0]["text"]), {"rows": []})
        self.assertEqual(result["items"][3]["total_lines"], 0)
        self.assertEqual(result["items"][3]["text"], "")
