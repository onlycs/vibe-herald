"""`herald dev` / `herald homelab`: filed anywhere, approved only by the
owner's 👍 reaction on the card the bridge posts, run once in the bridge
through think.delegate, and reported back under the card."""

from __future__ import annotations

import json
import os
import pathlib
import re
import sys
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from herald import approvals, devwork, red, think  # noqa: E402
from herald.chat import cards  # noqa: E402
from test_chat_bridge import OWNER, BridgeCase  # noqa: E402


class Filing(unittest.TestCase):
    def test_filing_needs_no_credentials_and_files_only_an_approval(self):
        env = {"HERALD_OPENCODE_SESSION": "ses_abc", "HERALD_CHAT_TOPIC": "signal:dm"}
        with mock.patch.dict(os.environ, env):
            os.environ.pop("OPENCODE_SERVER_PASSWORD", None)
            asker = devwork.asker_from_env()
            aid = devwork.file("dev", "fix the reconnect backoff", asker=asker, topic="signal:dm")
        row = approvals.get(aid)
        self.assertEqual((row["kind"], row["state"]), ("dev.request", "pending"))
        p = json.loads(row["payload"])
        self.assertEqual(p["request"], "fix the reconnect backoff")
        self.assertIn("ses_abc", p["asker"])
        with self.assertRaises(ValueError):
            devwork.file("prod", "x", asker="a")
        with self.assertRaises(ValueError):
            red.request("dev.request", p, actor="x")     # not through the yes/no path

    def test_card_text(self):
        text = devwork.render({"target": "homelab", "request": "raise memory to 3Gi\nand restart",
                               "asker": "Angad, in chat"})
        self.assertIn("raise memory to 3Gi\nand restart", text)
        self.assertIn("homelab", text)
        self.assertIn("Asked by: Angad, in chat", text)
        self.assertIn("Only a reaction counts", text)

    def test_report_summary_and_commits(self):
        long = ("Did it. See https://example.org/x and [the PR](https://github.com/a/b/pull/1).\n\n"
                + "More detail. " * 200 + "\n\nCommitted 4f1c2ab and 9e8d7c6b5a.")
        r = devwork.report({"target": "dev"}, {"ok": True, "text": long, "session_id": "ses_1"})
        self.assertIn("dev finished (session ses_1)", r)
        self.assertNotIn("https://", r)
        self.assertIn("Commits: 4f1c2ab, 9e8d7c6b5a", r)
        self.assertLess(len(r), 2000)
        self.assertEqual(devwork.commits("1234567 deadbeef abcdef1 HEAD~2"), ["abcdef1"])
        f = devwork.report({"target": "homelab"}, {"ok": False, "error": "usage limit", "rate_limited": True,
                                                   "session_id": "ses_2", "text": ""})
        self.assertIn("homelab did not finish", f)
        self.assertIn("usage limit", f)

    def test_expiry(self):
        aid = devwork.file("dev", "x", asker="a")
        # Other tests may have left pending cards in the shared database; this
        # one only answers for its own.
        self.assertGreaterEqual(devwork.expire_old(now=time.time() + devwork.TTL + 1), 1)
        self.assertEqual(approvals.get(aid)["state"], "expired")


class Approving(BridgeCase):
    def setUp(self):
        super().setUp()
        from herald import agenttoken, db
        with db.session() as con:          # a run left by another test would hold the dev queue
            con.execute("DELETE FROM agent_runs")
        agenttoken._reset_for_tests()
        self.runs = []
        self.result = {"ok": True, "text": "Done; committed abc1234.", "session_id": "ses_dev"}

        def fake_run(p, approval_id=None, **kw):
            self.runs.append((p, approval_id))
            return self.result
        p = mock.patch.object(devwork, "run", side_effect=fake_run)
        p.start()
        self.addCleanup(p.stop)

    def file_and_post(self, text="/dev fix the backoff"):
        self.say(text)
        card_text = self.texts()[-1]
        code = re.search(r"\((A\d+)\)", card_text).group(1)
        card = cards.by_code(code)
        return card

    def react(self, card, emoji, sender=OWNER):
        ev = self.event(emoji, kind="reaction", reply_to=card["message_id"], sender=sender)
        worker = self.b.accept(ev, self.state)
        if worker:
            worker.join(10)
        threading = __import__("threading")
        deadline = time.time() + 15
        while time.time() < deadline:      # a run thread starts the pump, which may start more
            alive = [t for t in threading.enumerate() if t.name.startswith("devwork-")]
            if not alive:
                break
            for t in alive:
                t.join(max(0.1, deadline - time.time()))

    def approval(self, card):
        aid = int(card["options"][0][1].split(":")[1])
        return approvals.get(aid)

    def test_the_card_shows_the_request_and_asks_for_a_reaction(self):
        card = self.file_and_post("/dev fix the backoff in matrix.py")
        self.assertTrue(cards.reaction_only(card))
        text = self.texts()[-1]
        self.assertIn("fix the backoff in matrix.py", text)
        self.assertIn("Asked by: Angad, in chat", text)
        self.assertIn("React 👍 to approve", text)
        self.assertEqual(self.runs, [])

    def test_thumbs_up_runs_it_once_and_reports_under_the_card(self):
        card = self.file_and_post()
        self.react(card, "👍")
        self.assertEqual(len(self.runs), 1)
        p, aid = self.runs[0]
        self.assertEqual(p["request"], "fix the backoff")
        self.assertEqual(approvals.get(aid)["state"], "done")
        report_mid = next(mid for conv, text, mid in self.signal.sent if text.startswith(f"dev #{aid} finished"))
        self.assertEqual(self.signal.reply_to[report_mid], card["message_id"])
        self.assertIn("Commits: abc1234", self.signal.texts()[-1])
        from herald import db
        with db.session() as con:
            act = con.execute("SELECT * FROM actions WHERE approval_id=?", (aid,)).fetchone()
        self.assertEqual((act["tier"], act["kind"]), ("red", "dev.request"))
        self.react(card, "👍")                     # single use
        self.assertEqual(len(self.runs), 1)

    def test_a_typed_yes_or_another_emoji_does_not_run_it(self):
        card = self.file_and_post()
        self.say(f"yes {card['code']}")
        self.assertIn("Only your 👍 reaction", self.texts()[-1])
        self.say("yes", reply_to=card["message_id"])
        self.react(card, "✅")
        self.react(card, "❤️")
        self.assertEqual(self.runs, [])
        self.assertEqual(self.approval(card)["state"], "pending")

    def test_only_the_owner_s_reaction_counts(self):
        card = self.file_and_post()
        self.react(card, "👍", sender="+15559999")
        self.assertEqual(self.runs, [])
        self.assertEqual(self.approval(card)["state"], "pending")

    def test_thumbs_down_rejects(self):
        card = self.file_and_post()
        self.react(card, "👎")
        self.assertEqual(self.approval(card)["state"], "denied")
        self.react(card, "👍")
        self.assertEqual(self.runs, [])

    def test_an_expired_card_runs_nothing(self):
        card = self.file_and_post()
        from herald import db
        with db.session() as con:
            con.execute("UPDATE chat_cards SET expires_at=? WHERE id=?", (time.time() - 1, card["id"]))
        self.react(card, "👍")
        self.assertEqual(self.runs, [])

    def test_a_request_filed_from_a_session_shell_gets_its_card(self):
        aid = devwork.file("homelab", "add a PVC", asker="a Herald session (ses_x)", topic="signal:dm")
        for row in devwork.unposted():
            self.b._post_devwork_card(row)
        self.assertIn("add a PVC", self.texts()[-1])
        self.assertEqual(devwork.unposted(), [])
        p = json.loads(approvals.get(aid)["payload"])
        self.assertTrue(p["card_message"])

    def test_a_failure_is_reported(self):
        self.result = {"ok": False, "error": "OpenCode unreachable", "session_id": None}
        card = self.file_and_post()
        self.react(card, "👍")
        report = next(t for t in self.texts() if "did not finish" in t)
        self.assertRegex(report, r"^dev #\d+ did not finish")
        self.assertIn("OpenCode unreachable", report)


def tokened(p: dict, approval_id: int) -> dict:
    """A payload as the bridge leaves it after the owner's 👍: with its token."""
    from herald import agenttoken
    token, _ = agenttoken.mint(approval_id, **devwork.token_fields(p))
    return dict(p, token=token)


class Dispatch(unittest.TestCase):
    """devwork.run -> think.delegate against the fake OpenCode server."""

    def setUp(self):
        from test_opencode import FakeOpenCode
        self.fake = FakeOpenCode()
        self.addCleanup(self.fake.close)
        from herald import agenttoken
        agenttoken._reset_for_tests()
        self.state: dict = {}
        for p in (mock.patch.dict(os.environ, {"HERALD_OPENCODE_URL": self.fake.url,
                                               "OPENCODE_SERVER_PASSWORD": "pw"}),
                  mock.patch("herald.chat.state.get", side_effect=lambda k, d=None: self.state.get(k, d)),
                  mock.patch("herald.chat.state.put", side_effect=lambda k, v: self.state.__setitem__(k, v)),
                  mock.patch.object(think, "_record")):
            p.start()
            self.addCleanup(p.stop)

    def test_first_run_makes_a_long_lived_session_and_later_runs_reuse_it(self):
        with mock.patch.object(devwork, "_ensure_location") as ensure:
            r1 = devwork.run(tokened({"target": "dev", "request": "first thing"}, 1), approval_id=1)
            r2 = devwork.run(tokened({"target": "dev", "request": "second thing"}, 2), approval_id=2)
        ensure.assert_called()
        self.assertTrue(r1["ok"], r1)
        self.assertEqual(r1["session_id"], r2["session_id"])
        self.assertEqual(len(self.fake.sessions), 1)
        create = next(c for c in self.fake.calls if c[0] == "POST" and c[1] == "/api/session")
        body = create[2]
        self.assertEqual(body["location"], {"directory": "/data/work"})
        self.assertEqual(body["model"], {"providerID": "claude-agent", "id": "opus"})
        self.assertNotIn("permissions", body)           # the server's own allow-all
        prompts = [c[2] for c in self.fake.calls if c[0] == "POST" and c[1].endswith("/prompt")]
        self.assertEqual([p["delivery"] for p in prompts], ["queue", "queue"])
        self.assertIn("docs/fork-plan.md", prompts[0]["text"])     # preface on first use only
        self.assertNotIn("docs/fork-plan.md", prompts[1]["text"])
        self.assertEqual(self.state["devwork.dev.session"], r1["session_id"])

    def test_homelab_clones_on_first_use_and_prefaces_agents_md(self):
        from herald import opencode
        with mock.patch.object(opencode.Client, "run_shell", return_value=(0, "abc123\n")) as sh:
            r = devwork.run(tokened({"target": "homelab", "request": "check the nodes"}, 3), approval_id=3)
        cmd = sh.call_args.args[0]
        self.assertIn("git clone git@codeberg.org:tendulkar/homelab.git /data/ops/homelab", cmd)
        create = next(c for c in self.fake.calls if c[0] == "POST" and c[1] == "/api/session")
        self.assertEqual(create[2]["location"], {"directory": "/data/ops/homelab"})
        prompt = next(c[2] for c in self.fake.calls if c[0] == "POST" and c[1].endswith("/prompt"))
        self.assertTrue(prompt["text"].startswith("Read AGENTS.md and README.md in this repo first"))
        self.assertTrue(r["ok"], r)

    def test_a_failed_clone_is_an_error_not_a_silent_skip(self):
        from herald import opencode
        with mock.patch.object(opencode.Client, "run_shell", return_value=(128, "Permission denied")), \
                self.assertRaises(RuntimeError):
            devwork.run(tokened({"target": "homelab", "request": "x"}, 4), approval_id=4)


if __name__ == "__main__":
    unittest.main()
