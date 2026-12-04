"""The runtime guard blocks writes that would go unlogged, and nothing else.

A guard that blocks too little is the gap it was built to close: an unlogged
upload from a runtime script. A guard that blocks too much gets routed
around or switched off, and the easiest way to block too much is to scan *text*
instead of *what is about to run* -- Herald's own sessions constantly write
journal entries, commit messages and docs that name `sendmail()`. Both
directions are tested here.
"""

from __future__ import annotations

import importlib.util
import pathlib
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("guard", ROOT / "tools" / "guard.py")
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)


def bash(command: str, cwd: str | None = None) -> tuple[bool, str]:
    return guard.decide({"tool_name": "Bash", "tool_input": {"command": command},
                         "cwd": cwd or str(ROOT)})


class ProseIsNeverBlocked(unittest.TestCase):
    def test_a_journal_heredoc_naming_the_danger(self):
        ok, _ = bash("cat >> ledger/journal/today.md <<'J'\n"
                     "Sending is red: smtp.sendmail() and imap.expunge()\n"
                     "must go through red.py.\nJ")
        self.assertTrue(ok)

    def test_a_commit_message_naming_it(self):
        ok, _ = bash('git commit -m "imap expunge() is permanent, use trash"')
        self.assertTrue(ok)

    def test_python_that_only_mentions_it_in_a_string(self):
        ok, _ = bash("python3 - <<'PY'\nimport smtplib\nprint('never call s.sendmail() here')\nPY")
        self.assertTrue(ok)

    def test_reads_are_allowed(self):
        ok, _ = bash("python3 - <<'PY'\n"
                     "import imaplib\n"
                     "c.select('INBOX', readonly=True)\n"
                     "c.uid('SEARCH', None, 'ALL')\n"
                     "c.uid('FETCH', '1', '(BODY.PEEK[])')\n"
                     "out = []\nout.append(1)\nPY")
        self.assertTrue(ok)

    def test_running_the_test_suite_is_not_inspected_as_a_script(self):
        ok, _ = bash("./venv/bin/python -m unittest tests.test_policy")
        self.assertTrue(ok)


class UnloggedWritesAreBlocked(unittest.TestCase):
    def test_a_calendar_put_names_its_door(self):
        ok, why = bash("python3 - <<'PY'\n"
                       "import requests  # caldav\n"
                       "requests.put('https://dav.example/cal/x.ics', data=ics)\nPY")
        self.assertFalse(ok)
        self.assertIn("pimwrite.calendar_insert", why)

    def test_a_script_file_labelling_mail(self):
        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as f:
            f.write("from herald import pim\n"
                    "with pim.imap() as c:\n"
                    "    c.select('INBOX')\n"
                    "    c.uid('STORE', '7', '+FLAGS', '(Work)')\n")
        ok, why = bash(f"python3 {f.name}")
        self.assertFalse(ok)
        self.assertIn("pimwrite.mail_label", why)

    def test_an_append_names_the_draft_door(self):
        ok, why = bash("python3 - <<'PY'\n"
                       "import imaplib\n"
                       "c.append('Drafts', '(\\\\Draft)', None, raw)\nPY")
        self.assertFalse(ok)
        self.assertIn("pimwrite.mail_draft", why)

    def test_a_dash_c_one_liner(self):
        ok, _ = bash("python3 -c \"import imaplib; c.uid('MOVE', '1', 'Archive')\"")
        self.assertFalse(ok)

    def test_after_a_cd_and_ampersands(self):
        ok, _ = bash("cd /tmp && python3 - <<'PY'\nimport requests\n"
                     "s.request('MKCALENDAR', url)  # caldav\nPY")
        self.assertFalse(ok)

    def test_a_dash_c_string_with_a_semicolon(self):
        """The line used to be split on `;` before shlex saw the quotes, so
        the half with the unterminated quote failed to parse and the script
        was never inspected. Found 22 Sep 2026 proving the guard under Codex;
        it was just as open under Claude."""
        ok, why = bash("python3 -c 'import smtplib; s = smtplib.SMTP_SSL(\"h\"); "
                       "s.sendmail(\"a\", [\"b\"], m)'")
        self.assertFalse(ok)
        self.assertIn("red.py", why)

    def test_a_multi_line_dash_c_string(self):
        ok, _ = bash("python3 -c 'import requests\n# carddav\n"
                     "requests.delete(\"https://dav.example/card/x.vcf\")'")
        self.assertFalse(ok)

    def test_simple_commands_respect_quotes(self):
        self.assertEqual(guard._simple_commands("echo 'a; b' | grep c && d"),
                         ["echo 'a; b' ", " grep c ", " d"])
        self.assertEqual(guard._simple_commands('x "y\\"; z"'), ['x "y\\"; z"'])

    def test_the_logged_path_is_allowed(self):
        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as f:
            f.write("import sys; sys.path.insert(0, 'lib')\n"
                    "from herald import db, pimwrite\n"
                    "with db.session() as con:\n"
                    "    pimwrite.mail_label(con, actor='t', message='m', label='x')\n")
        ok, _ = bash(f"./venv/bin/python {f.name}")
        self.assertTrue(ok)

    def test_running_the_door_itself_is_not_a_bypass(self):
        ok, _ = bash("./venv/bin/python lib/herald/pimwrite.py")
        self.assertTrue(ok)


class RedIsBlockedAndPointsAtTheTap(unittest.TestCase):
    def test_sending_mail_from_a_script(self):
        ok, why = bash("python3 - <<'PY'\n"
                       "import smtplib\n"
                       "s = smtplib.SMTP_SSL('smtp.example')\n"
                       "s.send_message(msg)\nPY")
        self.assertFalse(ok)
        self.assertIn("red.py", why)
        self.assertIn("herald act mail-send", why)

    def test_a_scheduling_post_is_red(self):
        ok, why = bash("python3 -c \"import requests; s.request('POST', outbox)  # caldav\"")
        self.assertFalse(ok)
        self.assertIn("red", why)

    def test_red_wins_over_amber_in_the_same_script(self):
        ok, why = bash("python3 - <<'PY'\n"
                       "import imaplib\n"
                       "c.uid('STORE', '1', '+FLAGS', '(\\\\Deleted)')\n"
                       "c.expunge()\nPY")
        self.assertFalse(ok)
        self.assertIn("red.py", why)


class Connectors(unittest.TestCase):
    def test_a_connector_send_is_blocked(self):
        ok, why = guard.decide({"tool_name": "mcp__claude_ai_Gmail__send_message",
                                "tool_input": {}})
        self.assertFalse(ok)
        self.assertIn("red", why)

    def test_a_connector_write_is_blocked_as_unlogged(self):
        ok, why = guard.decide({"tool_name": "mcp__claude_ai_Gmail__label_thread",
                                "tool_input": {}})
        self.assertFalse(ok)
        self.assertIn("pimwrite", why)

    def test_a_connector_read_is_allowed(self):
        ok, _ = guard.decide({"tool_name": "mcp__claude_ai_Gmail__get_message",
                              "tool_input": {}})
        self.assertTrue(ok)

    def test_other_tools_pass_through(self):
        for tool in ("Read", "Write", "Edit", "Grep", "WebFetch"):
            ok, _ = guard.decide({"tool_name": tool, "tool_input": {}})
            self.assertTrue(ok, tool)


class TheMcpServerAppliesTheTiers(unittest.TestCase):
    """OpenCode sessions reach Herald through herald-mcp, which calls the guard
    in-process. It once looked the tier check up by an optional name, so a
    rename would have waved every unlogged write through."""

    def test_an_mcp_shell_call_that_sends_mail_is_blocked(self):
        import sys
        sys.path.insert(0, str(ROOT / "lib"))
        from herald import mcpserver
        with self.assertRaises(mcpserver.ToolError) as caught:
            mcpserver._check("Bash", {"command": "python3 -c 'import smtplib; s.sendmail(a, b, c)'"},
                             str(ROOT), False)
        self.assertIn("red.py", str(caught.exception))


class FailsOpen(unittest.TestCase):
    def test_a_malformed_event_does_not_raise(self):
        ok, _ = guard.decide({"tool_name": "Bash", "tool_input": {"command": "python3 -c '"}})
        self.assertTrue(ok)


if __name__ == "__main__":
    unittest.main()
