"""An extension's manifest `jobs`, as every scheduler sees them.

Extensions used to ship systemd unit templates, which a container and a Mac
never ran: umd's campus review timer simply did not exist in the container.
A job is declared once in the manifest and each scheduler builds its own form
of it. These pin that translation and the validation that keeps a bad entry
out of the table.
"""

from __future__ import annotations

import datetime as dt
import importlib.machinery
import importlib.util
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "lib"))

from herald import config, extensions  # noqa: E402
from setup import services  # noqa: E402


def _ext(base: pathlib.Path, name: str, jobs: list) -> extensions.Extension:
    path = base / name
    (path / "bin").mkdir(parents=True)
    (path / "bin" / "tool").write_text("#!/usr/bin/env python\nprint('hi')\n")
    (path / "bin" / "shell-tool").write_text("#!/bin/sh\necho hi\n")
    return extensions.Extension(name=name, path=path, manifest={"name": name, "jobs": jobs})


class Validation(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.base = pathlib.Path(td.name)

    def test_good_jobs_have_no_problems(self):
        ext = _ext(self.base, "good", [
            {"name": "review", "command": "herald cycle review", "at": ["07:45", "19:45"]},
            {"name": "tick", "command": "bin/tool tick", "every_minutes": 10},
            {"name": "serve", "command": ["bin/tool", "serve"], "keepalive": True},
        ])
        self.assertEqual(extensions.job_problems(ext), [])
        self.assertEqual([j["name"] for j in ext.jobs()], ["review", "tick", "serve"])

    def test_each_bad_entry_is_reported_and_left_out(self):
        ext = _ext(self.base, "bad", [
            {"name": "Bad Name", "command": "x", "every_minutes": 5},
            {"name": "nothing", "command": "x"},
            {"name": "both", "command": "x", "every_minutes": 5, "at": "06:00"},
            {"name": "late", "command": "x", "at": "25:00"},
            {"name": "zero", "command": "x", "every_minutes": 0},
            {"name": "nocmd", "every_minutes": 5},
            {"name": "fine", "command": "x", "at": "06:00"},
            {"name": "fine", "command": "y", "at": "07:00"},
        ])
        problems = extensions.job_problems(ext)
        self.assertEqual(len(problems), 7, problems)
        self.assertEqual([j["name"] for j in ext.jobs()], ["fine", "fine"])
        self.assertEqual(ext.jobs()[0]["at"], ["06:00"])


class Commands(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.ext = _ext(pathlib.Path(td.name), "demo", [])

    def test_herald_is_this_checkouts(self):
        self.assertEqual(self.ext.job_argv("herald cycle x"),
                         [str(config.ROOT / "bin" / "herald"), "cycle", "x"])

    def test_a_python_script_in_the_extension_runs_with_heralds_python(self):
        argv = self.ext.job_argv("bin/tool keepalive --quiet")
        self.assertEqual(argv, [config.python(), str((self.ext.path / "bin" / "tool").resolve()),
                                "keepalive", "--quiet"])

    def test_another_script_runs_as_itself(self):
        self.assertEqual(self.ext.job_argv(["bin/shell-tool"]),
                         [str((self.ext.path / "bin" / "shell-tool").resolve())])

    def test_a_path_outside_the_extension_is_left_alone(self):
        self.assertEqual(self.ext.job_argv("../../etc/passwd"), ["../../etc/passwd"])
        self.assertEqual(self.ext.job_argv("true"), ["true"])


class Schedulers(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.ext = _ext(pathlib.Path(td.name), "demo", [
            {"name": "review", "command": "herald cycle review", "at": ["07:45", "19:45"]},
            {"name": "tick", "command": "bin/tool", "every_minutes": 10},
            {"name": "serve", "command": "bin/tool serve", "keepalive": True},
        ])
        patcher = mock.patch.object(extensions, "enabled", return_value=[self.ext])
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_launchd_and_container_table_carries_them(self):
        jobs = services.extension_jobs()
        review = jobs["com.herald.ext.demo.review"]
        self.assertEqual(review["StartCalendarInterval"],
                         [{"Hour": 7, "Minute": 45}, {"Hour": 19, "Minute": 45}])
        self.assertEqual(jobs["com.herald.ext.demo.tick"]["StartInterval"], 600)
        self.assertTrue(jobs["com.herald.ext.demo.serve"]["KeepAlive"])
        with mock.patch.object(services.config, "secret", return_value=None):
            self.assertIn("com.herald.ext.demo.review", services.container_jobs())

    def test_the_supervisor_fires_a_job_at_its_time(self):
        loader = importlib.machinery.SourceFileLoader(
            "supervisor_for_jobs", str(ROOT / "bin" / "herald-supervisor"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        sup = importlib.util.module_from_spec(spec)
        loader.exec_module(sup)
        job = services.extension_jobs()["com.herald.ext.demo.review"]
        at = dt.datetime(2026, 12, 3, 19, 45, 3)
        self.assertTrue(sup.due(job, at, None, set(), 0))
        self.assertFalse(sup.due(job, at.replace(minute=46), None, set(), 0))

    def test_systemd_gets_a_service_and_a_timer(self):
        units = services.extension_units()
        self.assertEqual(sorted(units), [
            "herald-ext-demo-review.service", "herald-ext-demo-review.timer",
            "herald-ext-demo-serve.service",
            "herald-ext-demo-tick.service", "herald-ext-demo-tick.timer"])
        timer = units["herald-ext-demo-review.timer"]
        self.assertIn("OnCalendar=*-*-* 07:45:00", timer)
        self.assertIn("OnCalendar=*-*-* 19:45:00", timer)
        self.assertIn("OnUnitActiveSec=10min", units["herald-ext-demo-tick.timer"])
        self.assertIn("Restart=always", units["herald-ext-demo-serve.service"])
        self.assertIn(f"ExecStart={config.ROOT}/bin/herald cycle review",
                      units["herald-ext-demo-review.service"])


if __name__ == "__main__":
    unittest.main()
