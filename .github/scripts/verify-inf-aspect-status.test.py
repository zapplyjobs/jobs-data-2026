#!/usr/bin/env python3
"""Unit tests for the Dependabot read's decision in verify-inf-aspect-status.py (gate-wired).
The read is GREEN only at zero critical or high alerts over every page of every repo, and never
green when a read fails or Dependabot is disabled on a repo."""
import importlib.util
import pathlib
import unittest

_spec = importlib.util.spec_from_file_location(
    "vias", pathlib.Path(__file__).parent / "verify-inf-aspect-status.py")
vias = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(vias)


def alert(severity):
    return {"security_advisory": {"severity": severity}}


def clean():
    return {repo: [[]] for repo in vias.SECURITY_REPOS}


class SecurityDecisionTest(unittest.TestCase):
    def test_seven_repos_all_clean_is_green(self):
        status, evidence = vias.security_decision(clean())
        self.assertEqual(status, "GREEN")
        self.assertIn("across 7 repos", evidence)

    def test_critical_on_a_later_page_is_red(self):
        pages = clean()
        pages[vias.SECURITY_REPOS[1]] = [[alert("medium")] * 100, [alert("low"), alert("critical")]]
        status, evidence = vias.security_decision(pages)
        self.assertEqual(status, "RED")
        self.assertIn("1 critical/high", evidence)

    def test_only_low_and_medium_is_green(self):
        pages = clean()
        pages[vias.SECURITY_REPOS[0]] = [[alert("medium"), alert("low")]]
        self.assertEqual(vias.security_decision(pages)[0], "GREEN")

    def test_one_failed_read_is_never_green_and_names_the_repo(self):
        pages = clean()
        pages[vias.SECURITY_REPOS[3]] = None
        status, evidence = vias.security_decision(pages)
        self.assertEqual(status, "YELLOW")
        self.assertIn("UNVERIFIED", evidence)
        self.assertIn("job-board-aggregator", evidence)

    def test_every_read_failed_is_not_green(self):
        status, _ = vias.security_decision({repo: None for repo in vias.SECURITY_REPOS})
        self.assertNotEqual(status, "GREEN")

    def test_empty_page_list_reads_as_zero(self):
        pages = clean()
        pages[vias.SECURITY_REPOS[2]] = []
        self.assertEqual(vias.security_decision(pages)[0], "GREEN")


if __name__ == "__main__":
    unittest.main(verbosity=2)
