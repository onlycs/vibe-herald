"""The tier classifier has to tell code from prose, and err toward red.

Two failures shaped this file.

The first detector was a regex over text, and on the day it was written it
flagged its own documentation: a heredoc of prose explaining why
a sharing call is dangerous matched as a real one. A guard
that fires on descriptions of the danger blocks every session that writes about
it, which is how a safety control gets switched off. So the prose cases below
are as important as the code cases.

The second is the direction of error. A classifier for a safety control should
be wrong in one direction only: an unknown write is amber, never green, and
anything ambiguous between amber and red is red.
"""

from __future__ import annotations

import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

from herald import policy  # noqa: E402


def _tiers(src: str) -> list[tuple[str, str, str]]:
    return [(c.resource, c.method, c.tier) for c in policy.find_calls(src)]


class CodeNotProse(unittest.TestCase):
    def test_a_real_call_is_found(self):
        self.assertEqual(_tiers("import smtplib\ns.sendmail(a, b, m)"),
                         [("smtp", "sendmail", "red")])

    def test_the_call_named_in_a_string_is_not(self):
        self.assertEqual(_tiers("import smtplib\nprint('s.sendmail(a, b, m)')"), [])
        self.assertEqual(_tiers('import imaplib\nDOC = """c.uid(\'STORE\', 1)"""'), [])

    def test_the_call_named_in_a_comment_is_not(self):
        self.assertEqual(_tiers("import imaplib\n# c.expunge() is permanent\nx = 1"), [])

    def test_an_fstring_mentioning_it_is_not(self):
        self.assertEqual(_tiers("import smtplib\nmsg = f'never {x}.sendmail()'"), [])

    def test_a_fragment_that_does_not_parse_still_ignores_strings(self):
        self.assertEqual(_tiers("import smtplib\nprint('s.sendmail(a)'\nif"), [])

    def test_a_fragment_that_tokenizes_but_does_not_parse_still_catches_red(self):
        self.assertIn(("smtp", "sendmail", "red"), _tiers("s.sendmail(a, b, m)\nif"))

    def test_calls_across_lines_are_found(self):
        src = "import imaplib\nc.uid(\n    'MOVE',\n    '1',\n    'Archive')\n"
        self.assertEqual(_tiers(src), [("imap", "UID MOVE", "amber")])

    def test_unrelated_apis_are_ignored(self):
        self.assertEqual(_tiers("x = []\nx.append(1)\nd = {}\nd.copy()\nq.put(3)"), [])

    def test_a_list_append_in_imap_code_is_not_an_imap_append(self):
        self.assertEqual(_tiers("import imaplib\nout = []\nout.append(c.fetch(1, 'x'))"), [])


class Classification(unittest.TestCase):
    def test_reading_is_green(self):
        src = ("import imaplib\nc.select('INBOX', readonly=True)\n"
               "c.uid('SEARCH', None, 'ALL')\nc.uid('FETCH', '1:*', '(FLAGS)')\n"
               "import requests  # caldav\ns.request('PROPFIND', u)\ns.request('REPORT', u)\n"
               "requests.get(u)\n")
        self.assertEqual(policy.writes(src), [])

    def test_reaching_a_person_is_red(self):
        self.assertEqual(policy.worst(policy.writes("import smtplib\ns.send_message(m)")), "red")
        self.assertEqual(policy.worst(policy.writes(
            "import requests  # caldav\nrequests.post(outbox, data=itip)")), "red")

    def test_bypassing_the_trash_is_red(self):
        self.assertEqual(_tiers("import imaplib\nc.expunge()"), [("imap", "EXPUNGE", "red")])
        self.assertEqual(_tiers("import imaplib\nc.delete('Archive')"), [("imap", "DELETE", "red")])

    def test_one_uid_expunge_is_amber(self):
        """Removing one message by UID (UIDPLUS) is how a move works without
        MOVE, and how a replaced draft goes. EXPUNGE of everything is red."""
        self.assertEqual(_tiers("import imaplib\nc.uid('EXPUNGE', '4')"),
                         [("imap", "UID EXPUNGE", "amber")])

    def test_sharing_is_red(self):
        self.assertEqual(policy.worst(policy.writes("import imaplib\nc.setacl('INBOX', 'x', 'lr')")), "red")
        self.assertEqual(policy.worst(policy.writes(
            "import requests  # webdav\ns.request('ACL', u, data=x)")), "red")

    def test_ordinary_writes_are_amber(self):
        for src in ("import imaplib\nc.uid('STORE', '1', '+FLAGS', '(x)')",
                    "import imaplib\nc.append('Drafts', '(\\\\Draft)', None, raw)",
                    "import imaplib\nc.create('Receipts')",
                    "import requests  # caldav\ns.request('PUT', u, data=ics)",
                    "import requests  # caldav\ns.request('DELETE', u)",
                    "import urllib.request  # carddav\nurllib.request.Request(u, data=v, method='PUT')"):
            self.assertEqual(policy.worst(policy.writes(src)), "amber", src)

    def test_an_unknown_uid_command_is_never_green(self):
        self.assertEqual(_tiers("import imaplib\nc.uid(cmd, '1')"), [("imap", "UID ?", "amber")])
        self.assertEqual(policy.classify("dav", "FROBNICATE"), "amber")


class Connectors(unittest.TestCase):
    def test_sending_verbs_are_red(self):
        for name in ("mcp__claude_ai_Gmail__send_message",
                     "mcp__claude_ai_Gmail__forward", "mcp__claude_ai_Gmail__reply",
                     "mcp__drive__share_file"):
            self.assertEqual(policy.classify_mcp(name), "red", name)

    def test_reading_and_drafting_are_green(self):
        for name in ("mcp__claude_ai_Gmail__get_message",
                     "mcp__claude_ai_Gmail__search_threads",
                     "mcp__claude_ai_Gmail__list_drafts",
                     "mcp__claude_ai_Gmail__create_draft",
                     "mcp__claude_ai_Gmail__update_draft"):
            self.assertEqual(policy.classify_mcp(name), "green", name)

    def test_other_writes_are_amber(self):
        for name in ("mcp__claude_ai_Gmail__label_thread",
                     "mcp__claude_ai_Gmail__trash_message",
                     "mcp__claude_ai_Gmail__delete_label",
                     "mcp__claude_ai_Gmail__mark_thread_spam"):
            self.assertEqual(policy.classify_mcp(name), "amber", name)

    def test_an_unrecognised_verb_is_amber_not_green(self):
        self.assertEqual(policy.classify_mcp("mcp__x__frobnicate"), "amber")

    def test_non_connector_tools_are_not_classified(self):
        self.assertIsNone(policy.classify_mcp("Bash"))


class TheDoorsThemselves(unittest.TestCase):
    """What check.py relies on: the doors make the calls and nothing else does."""

    def test_the_readers_make_no_writes(self):
        for rel in ("lib/herald/pim.py", "lib/herald/dav.py", "collectors/mail.py",
                    "collectors/calendars.py", "collectors/tasks.py", "collectors/contacts.py"):
            self.assertEqual(policy.writes((ROOT / rel).read_text()), [], rel)

    def test_pimwrite_has_no_red_call(self):
        calls = policy.writes((ROOT / "lib/herald/pimwrite.py").read_text())
        self.assertTrue(calls)
        self.assertEqual(policy.worst(calls), "amber")

    def test_red_py_holds_the_only_send(self):
        calls = policy.writes((ROOT / "lib/herald/red.py").read_text())
        self.assertIn(("smtp", "sendmail", "red"), [(c.resource, c.method, c.tier) for c in calls])


class Tiers(unittest.TestCase):
    def test_worst_picks_the_highest(self):
        self.assertEqual(policy.worst(["green", "amber"]), "amber")
        self.assertEqual(policy.worst(["amber", "red", "green"]), "red")
        self.assertEqual(policy.worst([]), "green")

    def test_an_invented_tier_is_rejected(self):
        with self.assertRaises(ValueError):
            policy.validate_tier("orange")


if __name__ == "__main__":
    unittest.main()
