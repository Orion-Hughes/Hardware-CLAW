import unittest
from hardware_claw.projects.observability import observability


class ObservabilityTests(unittest.TestCase):
    def extract(self, rows):
        return observability({"version": 8, "files": {
            "README.md": "| event | contains | clock_ms | meaning |\n|---|---|---|---|\n" + rows,
            "src/main.cpp": 'log("[A] t=%lu"); log("[B]");'}})

    def test_version_clock_and_optional_clock(self):
        m = self.extract("| a | `[A]` | t= | sample |\n| b | [B] | - | end |")
        self.assertEqual(m["project_version"], 8)
        self.assertEqual(m["events"]["a"]["clock_prefix"], "t=")
        self.assertNotIn("clock_prefix", m["events"]["b"])
        self.assertFalse(m["issues"])

    def test_duplicates_stale_and_legacy(self):
        m = self.extract("a|[A]|-|x\na|[B]|-|y\nc|[C]|-|z")
        self.assertEqual(len(m["issues"]), 3)
        self.assertFalse(m["events"])
        self.assertFalse(observability({"version": 1, "files": {}})["events"])
