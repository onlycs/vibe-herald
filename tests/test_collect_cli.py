"""`herald collect`: --max-purges reaches a named collector, and is refused
without one (lifting a removal limit is for one pass someone chose)."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import pathlib
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))


def load_cli():
    loader = importlib.machinery.SourceFileLoader("herald_cli_collect", str(ROOT / "bin" / "herald"))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


class MaxPurges(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cli = load_cli()

    def run_cli(self, *argv):
        h = self.cli
        fake = {"campus_calendar": pathlib.Path("/x/campus_calendar.py"), "mail": pathlib.Path("/x/mail.py")}
        with mock.patch.object(sys, "argv", ["herald", "collect", *argv]), \
                mock.patch.object(h, "_discover", return_value=fake), \
                mock.patch.object(h, "_requires", return_value=[]), \
                mock.patch.object(h.capabilities, "unmet", return_value=[]), \
                mock.patch.object(h, "_due", return_value=(True, "")), \
                mock.patch.object(h.subprocess, "run",
                                  return_value=mock.Mock(returncode=0)) as run:
            rc = h.main()
        return rc, [c.args[0] for c in run.call_args_list]

    def test_passed_to_the_named_collector(self):
        rc, calls = self.run_cli("campus_calendar", "--max-purges", "560")
        self.assertEqual(rc, 0)
        self.assertEqual(calls[0][-3:], ["/x/campus_calendar.py", "--max-purges", "560"])

    def test_refused_without_a_named_collector(self):
        rc, calls = self.run_cli("--max-purges", "560")
        self.assertEqual(rc, 2)
        self.assertEqual(calls, [])

    def test_absent_flag_adds_nothing(self):
        rc, calls = self.run_cli("campus_calendar")
        self.assertEqual(calls[0][-1], "/x/campus_calendar.py")


if __name__ == "__main__":
    unittest.main()
