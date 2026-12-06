"""Test-wide setup: a throwaway $HERALD_HOME for the whole run.

Before this existed the suite read and wrote whichever home the developer had
(by default ~/.herald), so a test run could leave a ledger, debug traces and a
pre-commit hook behind, and a developer's own config changed what the tests
saw.

The home's config.json pins the engine settings to upstream Herald's legacy
defaults (Claude and Codex enabled, no default chosen). Most engine and bridge
tests were written against those; this fork ships `opencode` as the default
engine in config/defaults.json, and the tests for that override this config
explicitly (tests/test_opencode.py).
"""

from __future__ import annotations

import atexit
import json
import os
import pathlib
import shutil
import tempfile

if not os.environ.get("HERALD_TEST_KEEP_HOME"):
    _home = pathlib.Path(tempfile.mkdtemp(prefix="herald-test-home-"))
    (_home / "config.json").write_text(json.dumps({
        "mode": "maintainer",
        "engines": {"enabled": None, "default_engine": None},
        # The bridge tests written before reactions and parallel turns test
        # the edited progress message and steering; tests/test_chat_status.py
        # turns the new behaviour on.
        "chat": {"progress": "message", "parallel": False},
    }))
    os.environ["HERALD_HOME"] = str(_home)
    atexit.register(shutil.rmtree, _home, ignore_errors=True)


import sys  # noqa: E402

import pytest  # noqa: E402

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "lib"))


@pytest.fixture(autouse=True)
def _fresh_config():
    """Re-read config before every test. Several tests point config at a home
    of their own and reload; the cache they leave behind would otherwise be
    what the next test reads."""
    import importlib

    from herald import config
    want = os.environ.get("HERALD_HOME")
    default = pathlib.Path("~/.herald").expanduser()
    if want and pathlib.Path(config.HOME) == default != pathlib.Path(want).expanduser():
        # test_config/test_capabilities reload the module without HERALD_HOME
        # in their tearDown, which points it at the real ~/.herald. Only that
        # is repaired: a class that patches config.HOME for all its tests
        # (test_browse_daemon) keeps its own home.
        importlib.reload(config)
    config.reload()
    yield
