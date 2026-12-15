"""Generation bookkeeping only; no firmware, model or simulator acceptance."""
import hashlib
import unittest

from hardware_claw.coordinator.store import WorkflowError
from hardware_claw.stages.generation_records import GenerationNotes, RepairResponse


def project(version, files):
    return {
        "project_id": "records-fixture", "version": version,
        "files": [{"path": path, "sha256": hashlib.sha256(text.encode()).hexdigest()}
                  for path, text in files.items()],
    }


class GenerationRecordTests(unittest.TestCase):
    def test_source_requires_prior_readme_without_a_prescribed_text_format(self):
        start = project(0, {})
        notes = GenerationNotes(start)
        for paths in (["src/task.cpp"], ["include/bus.h"], ["sketch.ino"],
                      ["README.md", "src/task.c"]):
            with self.subTest(paths=paths):
                with self.assertRaises(WorkflowError) as error:
                    notes.require_outline(paths)
                self.assertEqual(error.exception.code, "IMPLEMENTATION_NOTES_REQUIRED")
        notes.require_outline(["README.md"])
        planned = project(1, {"README.md": "Free-form intended behavior, not a fixed heading."})
        notes.observe_write(start, planned, ["README.md"])
        notes.require_outline(["src/task.cpp", "include/bus.h"])

    def test_plan_snapshot_precedes_source_and_survives_final_readme(self):
        start = project(0, {})
        notes = GenerationNotes(start)
        planned = project(1, {"README.md": "Intended behavior; still unimplemented"})
        notes.observe_write(start, planned, ["README.md"])
        written = project(2, {"README.md": "Current behavior; runtime not checked", "src/main.cpp": "source"})
        notes.observe_write(planned, written, ["README.md", "src/main.cpp"])
        self.assertEqual(notes.planning()["status"], "recorded_before_source")
        self.assertEqual(notes.planning()["readme"]["version"], 1)
        self.assertEqual(notes.planning()["first_source_change"]["version"], 2)
        self.assertEqual(notes.planning()["readme"]["sha256"], planned["files"][0]["sha256"])

    def test_simultaneous_or_late_readme_is_not_a_prior_plan(self):
        for separate in (False, True):
            with self.subTest(separate=separate):
                start = project(0, {})
                notes = GenerationNotes(start)
                first = project(1, {"src/main.cpp": "source"} | ({} if separate else {"README.md": "text"}))
                notes.observe_write(start, first, [row["path"] for row in first["files"]])
                if separate:
                    last = project(2, {"src/main.cpp": "source", "README.md": "late"})
                    notes.observe_write(first, last, ["README.md"])
                self.assertEqual(notes.planning()["status"], "not_recorded")

    def test_net_changes_do_not_count_noop_or_reverted_writes(self):
        start = project(3, {"src/main.cpp": "old", "README.md": "old"})
        notes = GenerationNotes(start)
        final = project(8, {"src/main.cpp": "old", "README.md": "new", "include/config.h": "new"})
        rows = {row["path"]: row for row in notes.changes(final)["files"]}
        self.assertNotIn("src/main.cpp", rows)
        self.assertEqual(rows["README.md"]["change"], "modified")
        self.assertEqual(rows["include/config.h"]["change"], "added")

    def test_repair_accounting_rejects_omissions_duplicates_and_unknown_ids(self):
        start = project(0, {"src/main.cpp": "old"})
        notes = GenerationNotes(start)
        for responses, code in (
                ([], "REPAIR_RESPONSE_INCOMPLETE"),
                ([RepairResponse(item_id="other", disposition="not_changed", reason="unrelated")],
                 "REPAIR_RESPONSE_INVALID"),
                ([RepairResponse(item_id="issue", disposition="not_changed", reason="checked")] * 2,
                 "REPAIR_RESPONSE_INVALID")):
            with self.subTest(code=code):
                with self.assertRaises(WorkflowError) as error:
                    notes.validate_responses(responses, {"issue"}, start, candidate=True)
                self.assertEqual(error.exception.code, code)

    def test_changed_requires_real_net_difference_and_existing_file(self):
        start = project(0, {"src/main.cpp": "old", "README.md": "old"})
        notes = GenerationNotes(start)
        final = project(2, {"src/main.cpp": "old", "README.md": "changed"})
        for path, code in (("src/main.cpp", "REPAIR_CHANGE_UNPROVEN"),
                           ("unknown.cpp", "REPAIR_RESPONSE_INVALID")):
            with self.subTest(path=path):
                with self.assertRaises(WorkflowError) as error:
                    notes.validate_responses([
                        RepairResponse(item_id="issue", disposition="changed", reason="claimed", files=[path])
                    ], {"issue"}, final, candidate=True)
                self.assertEqual(error.exception.code, code)
        notes.validate_responses([
            RepairResponse(item_id="issue", disposition="changed", reason="documented", files=["README.md"])
        ], {"issue"}, final, candidate=True)

    def test_disagreement_is_recorded_and_blocker_cannot_be_a_candidate(self):
        state = project(0, {"src/main.cpp": "old"})
        notes = GenerationNotes(state)
        notes.validate_responses([
            RepairResponse(item_id="issue", disposition="not_changed",
                           reason="Current source contradicts the suggested cause.", files=["src/main.cpp"])
        ], {"issue"}, state, candidate=True)
        blocked = [RepairResponse(item_id="issue", disposition="blocked", reason="Missing specification.")]
        notes.validate_responses(blocked, {"issue"}, state, candidate=False)
        with self.assertRaises(WorkflowError) as error:
            notes.validate_responses(blocked, {"issue"}, state, candidate=True)
        self.assertEqual(error.exception.code, "REPAIR_RESPONSE_BLOCKED")
