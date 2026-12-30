"""Frontmatter: quoted values are JSON-style (`"\\bMR\\b"` in the file must reach the regex as \\bMR\\b), and every key a
shipped file uses is in its kind's row of CONTRIBUTING.md."""
from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))
from bridgelib import ledger, workskills  # noqa: E402


class QuotedTriggers(unittest.TestCase):
    def test_playbook_word_boundary_trigger_matches_a_bare_word(self):
        books = ledger.load_playbooks()
        self.assertIn("\\bMR\\b", books["review-change"]["triggers"])
        self.assertEqual(ledger.classify("the MR", books)[0][0], "review-change")

    def test_work_skill_escaped_dot_matches_a_file_name(self):
        skills = workskills.load_skills()
        self.assertIn("Test\\.java", skills["impl-test"]["triggers"])
        self.assertEqual(workskills.classify("touch OrderServiceTest.java", skills)[0][0], "impl-test")
        self.assertNotIn("impl-test", [n for n, _ in workskills.classify("touch OrderServiceTestXjava", skills)])


class DocumentedKeys(unittest.TestCase):
    def test_every_key_in_use_is_in_the_row_of_its_kind(self):
        rows = (ROOT / "CONTRIBUTING.md").read_text().splitlines()
        for kind in ("roles", "playbooks", "work-skills"):
            row = next(line for line in rows if line.startswith("|") and f"| `{kind}/` |" in line)
            keys = {}
            for f in sorted((ROOT / kind).glob("*.md")):
                for line in f.read_text().split("---")[1].strip().splitlines():
                    keys.setdefault(line.partition(":")[0], f.name)
            self.assertTrue(keys, kind)
            for key, used_in in keys.items():
                with self.subTest(kind=kind, key=key, used_in=used_in):
                    self.assertTrue(re.search(rf"`{re.escape(key)}`", row), f"document `{key}` in the {kind}/ row")


if __name__ == "__main__":
    unittest.main()
