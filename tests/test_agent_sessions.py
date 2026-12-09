"""`herald agent`: the dev/homelab sessions' status, reports, interrupts,
follow-ups (each needing the owner's 👍) and the queue, plus the Herald turn a
landing report wakes. Bridge behaviour with a stand-in run; the OpenCode side
against tests/test_opencode.py's fake server."""

from __future__ import annotations

import json
import os
import pathlib
import re
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from herald import approvals, db, devwork, red, think  # noqa: E402
from herald.chat import cards  # noqa: E402
from test_chat_bridge import OWNER, BridgeCase  # noqa: E402


def join_devwork(timeout=15):
    """Until no devwork thread (run, pump, wake) is left: one starts the next."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        alive = [t for t in threading.enumerate() if t.name.startswith("devwork-")
                 and t is not threading.current_thread()]
        if not alive:
            return
        for t in alive:
            t.join(max(0.1, deadline - time.time()))


def actions(kind):
    with db.session() as con:
        return [dict(r) for r in con.execute("SELECT * FROM actions WHERE kind=? ORDER BY id", (kind,))]


class Queue(BridgeCase):
    """Approved prompts wait while their target is busy and go in order."""

    def setUp(self):
        super().setUp()
        with db.session() as con:
            con.execute("DELETE FROM agent_runs")
        from herald import agenttoken
        agenttoken._reset_for_tests()
        self.b._BRIDGE_STATE["state"] = self.state
        self.addCleanup(self.b._BRIDGE_STATE.clear)
        self.sent: list[tuple] = []
        self.gates: dict[str, threading.Event] = {}
        self.result = {}

        def fake_run(p, approval_id=None, row=None):
            self.sent.append((approval_id, p))
            devwork._update(approval_id, session_id=p.get("session") or "ses_dev", first_message=f"m{approval_id}")
            gate = self.gates.get(p["request"])
            if gate:
                gate.wait(10)
            return dict({"ok": True, "text": f"did {p['request']}; committed abc{approval_id}123.",
                         "session_id": p.get("session") or "ses_dev"}, **self.result)
        for patcher in (mock.patch.object(devwork, "run", side_effect=fake_run),
                        mock.patch.object(devwork, "transcript_tail", return_value="> prompt\nreply")):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(self.release)

    def release(self):
        for gate in self.gates.values():
            gate.set()
        join_devwork()

    def queued_as(self, card, state="queued"):
        """The run of an approved card, once its thread has queued it."""
        aid = int(card["options"][0][1].split(":")[1])
        for _ in range(100):
            row = devwork.get(aid)
            if row and (state is None or row["state"] == state):
                return aid
            time.sleep(0.05)
        self.fail(f"#{aid} never reached {state}")

    def started(self, n=1):
        for _ in range(100):
            if len(self.sent) >= n:
                return
            time.sleep(0.05)
        self.fail("nothing was sent")

    def card(self):
        code = re.search(r"\((A\d+)\)", self.texts()[-1]).group(1)
        return cards.by_code(code)

    def react(self, card, emoji="👍"):
        ev = self.event(emoji, kind="reaction", reply_to=card["message_id"])
        worker = self.b.accept(ev, self.state)
        if worker:
            worker.join(10)

    def file(self, text):
        self.say(f"/dev {text}")
        return self.card()

    def test_busy_session_queues_and_delivers_in_order(self):
        self.gates["first"] = threading.Event()
        c1 = self.file("first")
        self.react(c1)
        self.started()
        c2, c3 = self.file("second"), self.file("third")
        self.react(c2)
        id2 = self.queued_as(c2)
        self.react(c3)
        id3 = self.queued_as(c3)
        id1 = self.queued_as(c1, "running")
        st = next(x for x in devwork.status() if x["target"] == "dev")
        self.assertEqual(st["state"], "running")
        self.assertEqual(st["run"]["id"], id1)
        self.assertEqual([r["id"] for r in st["queue"]], [id2, id3])
        for _ in range(100):
            if any(f"#{id3} is queued" in t for t in self.texts()):
                break
            time.sleep(0.05)
        self.assertTrue(any(f"#{id3} is queued" in t and f"busy with #{id1}" in t and f"then #{id2}" in t
                            for t in self.texts()))
        self.assertEqual([a for a, _ in self.sent], [id1])
        self.gates["first"].set()
        join_devwork()
        self.assertEqual([a for a, _ in self.sent], [id1, id2, id3])
        self.assertEqual([devwork.get(i)["state"] for i in (id1, id2, id3)], ["done"] * 3)
        self.assertIn("did second", devwork.get(id2)["report"])
        # Each report lands under its own card.
        for card, aid in ((c1, id1), (c2, id2), (c3, id3)):
            mid = next(m for _, t, m in self.signal.sent if t.startswith(f"dev #{aid} finished"))
            self.assertEqual(self.signal.reply_to[mid], card["message_id"])

    def test_a_queued_prompt_can_be_cancelled_before_it_starts(self):
        self.gates["first"] = threading.Event()
        c1 = self.file("first")
        self.react(c1)
        self.started()
        c2 = self.file("second")
        self.react(c2)
        id2 = self.queued_as(c2)
        devwork.cancel(id2, by="a Herald session (ses_x)")
        with self.assertRaises(ValueError):
            devwork.cancel(id2, by="again")
        self.gates["first"].set()
        join_devwork()
        self.assertNotIn(id2, [a for a, _ in self.sent])
        self.assertEqual(devwork.get(id2)["state"], "cancelled")
        self.assertEqual(actions("agent.cancel")[-1]["actor"], "a Herald session (ses_x)")

    def test_a_running_prompt_cannot_be_cancelled_only_interrupted(self):
        self.gates["first"] = threading.Event()
        c1 = self.file("first")
        self.react(c1)
        self.started()
        id1 = self.queued_as(c1, "running")
        with self.assertRaisesRegex(ValueError, "interrupt"):
            devwork.cancel(id1, by="x")
        devwork.request_interrupt(id1, by="a Herald session (ses_x)")
        from herald import opencode
        with mock.patch.object(opencode.Client, "interrupt", return_value=True) as abort:
            self.b._devwork_interrupts()
            self.b._devwork_interrupts()          # once only
        abort.assert_called_once_with("ses_dev")
        notice = self.texts()[-1]
        self.assertIn(f"Stopped dev #{id1}", notice)
        self.assertIn("interrupted by a Herald session (ses_x)", notice)
        self.assertEqual(actions("agent.interrupt")[-1]["tier"], "amber")
        self.result = {"ok": False, "error": "the session ended: interrupted"}
        self.gates["first"].set()
        join_devwork()
        self.assertEqual(devwork.get(id1)["state"], "interrupted")

    def test_a_followup_needs_its_own_thumbs_up_and_goes_into_the_same_session(self):
        c1 = self.file("first")
        self.react(c1)
        join_devwork()
        id1 = int(c1["options"][0][1].split(":")[1])
        aid = devwork.file_followup(id1, "also add a test\nfor the retry", asker="a Herald session (ses_x)",
                                    topic="signal:dm")
        for row in devwork.unposted():
            self.b._post_devwork_card(row)
        text = self.texts()[-1]
        self.assertIn("Send this follow-up to the dev session?", text)
        self.assertIn("also add a test\nfor the retry", text)       # exactly as it will be sent
        self.assertIn(f"continues #{id1}", text)
        card = self.card()
        self.assertTrue(cards.reaction_only(card))
        self.say(f"yes {card['code']}")
        self.react(card, "✅")
        join_devwork()
        self.assertEqual(approvals.get(aid)["state"], "pending")
        self.assertEqual(len(self.sent), 1)
        with self.assertRaises(ValueError):
            red.request("agent.followup", json.loads(approvals.get(aid)["payload"]), actor="x")
        self.react(card)
        join_devwork()
        self.assertEqual(len(self.sent), 2)
        sent_id, p = self.sent[-1]
        self.assertEqual((sent_id, p["parent"], p["session"], p["request"]),
                         (aid, id1, "ses_dev", "also add a test\nfor the retry"))
        self.assertEqual(devwork.get(aid)["kind"], "followup")
        self.assertTrue(any(t.startswith(f"dev follow-up #{aid} finished") for t in self.texts()))

    def test_a_report_wakes_herald_in_the_topic_it_came_from(self):
        c1 = self.file("first")
        self.react(c1)
        join_devwork()
        for _ in range(100):
            if self.calls:
                break
            time.sleep(0.05)
        id1 = int(c1["options"][0][1].split(":")[1])
        self.assertEqual(len(self.calls), 1)
        prompt = self.calls[0]["prompt"]
        self.assertIn("not from Angad", prompt)
        self.assertIn(f"herald agent report {id1}", prompt)
        self.assertIn(f"herald agent followup {id1}", prompt)
        self.assertEqual(self.calls[0]["cancel_key"], "signal:dm")

    def test_waking_can_be_turned_off(self):
        real = self.b.config.get
        with mock.patch.object(self.b.config, "get",
                               side_effect=lambda k, d=None: False if k == "devwork.wake" else real(k, d)):
            c1 = self.file("first")
            self.react(c1)
            join_devwork()
            time.sleep(0.3)
        self.assertEqual(self.calls, [])


class AgainstOpenCode(unittest.TestCase):
    """pump, interrupt, follow-up, activity and the tail against the fake server."""

    def setUp(self):
        from test_opencode import FakeOpenCode
        self.fake = FakeOpenCode()
        self.addCleanup(self.fake.close)
        self.chat_state: dict = {}
        for p in (mock.patch.dict(os.environ, {"HERALD_OPENCODE_URL": self.fake.url,
                                               "OPENCODE_SERVER_PASSWORD": "pw"}),
                  mock.patch("herald.chat.state.get", side_effect=lambda k, d=None: self.chat_state.get(k, d)),
                  mock.patch("herald.chat.state.put", side_effect=lambda k, v: self.chat_state.__setitem__(k, v)),
                  mock.patch.object(think, "_record"),
                  mock.patch.object(devwork, "_ensure_location")):
            p.start()
            self.addCleanup(p.stop)
        with db.session() as con:
            con.execute("DELETE FROM agent_runs")
        from herald import agenttoken
        agenttoken._reset_for_tests()

    def approve(self, p, kind="dev.request"):
        """What the bridge does on the owner's 👍: decide, mint the token, run."""
        from herald import agenttoken
        aid = approvals.request(actor="t", kind=kind, target=p["target"], summary="x", payload=p)
        approvals.decide(aid, approvals.APPROVED, by="signal:owner")
        token, expiry = agenttoken.mint(aid, **devwork.token_fields(p))
        with db.session() as con:
            con.execute("UPDATE approvals SET payload=? WHERE id=?",
                        (json.dumps(dict(p, token=token, token_expiry=expiry)), aid))
        red.execute(aid, actor="chat")
        return aid

    def test_interrupt_then_the_queue_goes_on_in_the_same_session(self):
        self.fake.script = "hang"
        a = self.approve({"target": "dev", "request": "long job"})
        b = self.approve({"target": "dev", "request": "next job"})
        finished = []
        t = threading.Thread(target=devwork.pump, args=("dev",),
                             kwargs={"on_finished": lambda r, res: finished.append((r["id"], r["state"]))})
        t.start()
        for _ in range(100):
            row = devwork.get(a)
            if row["first_message"]:
                break
            time.sleep(0.05)
        devwork.refresh(row)
        row = devwork.get(a)
        self.assertGreater(row["last_activity"], time.time() - 30)
        self.assertIn("> ", row["tail"])
        self.assertIn("shell: sleep 600 [completed]", row["tail"])
        st = next(x for x in devwork.status() if x["target"] == "dev")
        self.assertEqual((st["state"], st["run"]["id"], [q["id"] for q in st["queue"]]), ("running", a, [b]))
        self.assertEqual(self.fake.calls.count(("POST", f"/api/session/{row['session_id']}/prompt")), 0)
        devwork.request_interrupt(a, by="a Herald session")
        self.fake.script = "answer"
        self.assertTrue(devwork.send_interrupt(devwork.due_interrupts()[0]))
        t.join(30)
        self.assertEqual(finished, [(a, "interrupted"), (b, "done")])
        ra, rb = devwork.get(a), devwork.get(b)
        self.assertEqual(ra["session_id"], rb["session_id"])
        self.assertEqual(rb["report"], "All done.")
        self.assertIn("> next job", rb["tail"])
        self.assertIn("All done.", rb["tail"])
        prompts = [c for c in self.fake.calls if c[0] == "POST" and c[1].endswith("/prompt")]
        self.assertEqual([c[2]["text"].rsplit("\n", 1)[-1] for c in prompts], ["long job", "next job"])
        self.assertEqual(len([c for c in self.fake.calls if c[1].endswith("/interrupt")]), 1)

    def test_a_followup_goes_into_its_parents_session_even_after_new(self):
        first = self.approve({"target": "dev", "request": "one"})
        devwork.pump("dev")
        old = devwork.get(first)["session_id"]
        fresh = self.approve({"target": "dev", "request": "two", "new_session": True})
        devwork.pump("dev")
        self.assertNotEqual(devwork.get(fresh)["session_id"], old)
        fid = devwork.file_followup(first, "one more thing", asker="t")
        p = json.loads(approvals.get(fid)["payload"])
        from herald import agenttoken
        approvals.decide(fid, approvals.APPROVED, by="signal:owner")
        token, expiry = agenttoken.mint(fid, **devwork.token_fields(p))
        with db.session() as con:
            con.execute("UPDATE approvals SET payload=? WHERE id=?",
                        (json.dumps(dict(p, token=token, token_expiry=expiry)), fid))
        red.execute(fid, actor="chat")
        devwork.pump("dev")
        self.assertEqual(devwork.get(fid)["session_id"], old)
        self.assertEqual(p["session"], old)
        last = [c for c in self.fake.calls if c[0] == "POST" and c[1].endswith("/prompt")][-1]
        self.assertEqual((last[1], last[2]["text"]), (f"/api/session/{old}/prompt", "one more thing"))
        self.assertEqual(self.chat_state["devwork.dev.session"], devwork.get(fresh)["session_id"],
                         "a follow-up does not move the target's current session")

    def test_a_run_sent_before_a_restart_is_collected_not_resent(self):
        a = self.approve({"target": "dev", "request": "x"})
        devwork.pump("dev")
        row = devwork.get(a)
        before = len([c for c in self.fake.calls if c[1].endswith("/prompt")])
        devwork._update(a, state="running", finished_at=None, report=None)
        devwork.pump("dev")
        self.assertEqual(devwork.get(a)["state"], "done")
        self.assertEqual(len([c for c in self.fake.calls if c[1].endswith("/prompt")]), before)
        self.assertEqual(devwork.get(a)["session_id"], row["session_id"])


class Cli(unittest.TestCase):
    """`herald agent` reads and asks through the database only."""

    def run_cli(self, *args):
        env = dict(os.environ)
        env.pop("OPENCODE_SERVER_PASSWORD", None)
        return subprocess.run([sys.executable, str(ROOT / "bin" / "herald"), "agent", *args],
                              capture_output=True, text=True, env=env, timeout=60)

    def setUp(self):
        with db.session() as con:
            con.execute("DELETE FROM agent_runs")
        now = time.time()
        self.ids = []
        for text, state in (("finished thing", "done"), ("busy thing", "running"), ("waiting thing", "queued")):
            aid = approvals.request(actor="t", kind="dev.request", target="dev", summary="x",
                                    payload={"target": "dev", "request": text})
            approvals.decide(aid, approvals.APPROVED, by="o")
            red.execute(aid, actor="chat")
            self.ids.append(aid)
            devwork._update(aid, state=state, session_id="ses_dev", started_at=now - 600 if state != "queued" else None,
                            last_activity=now - 20, finished_at=now - 5 if state == "done" else None,
                            report="Full report.\n\n" + "detail " * 500 + "\n\ncommitted 9f8e7d6" if state == "done" else None,
                            tail="> busy thing\n  · shell: make test [running]" if state == "running" else "> finished thing")

    def test_status_report_cancel_interrupt_followup(self):
        done, busy, waiting = self.ids
        out = self.run_cli("status").stdout
        self.assertRegex(out, r"dev\s+running\s+session ses_dev")
        self.assertIn(f"running #{busy} for 10m, last activity 20s ago", out)
        self.assertIn(f"queued 1: #{waiting} request: waiting thing", out)
        self.assertIn("homelab  idle", out)
        js = json.loads(self.run_cli("status", "--json").stdout)
        self.assertEqual(js["sessions"][0]["run"]["id"], busy)
        rep = self.run_cli("report", str(done)).stdout
        self.assertIn("detail " * 400, rep)                     # the whole reply, not the trimmed copy
        self.assertIn("commits: 9f8e7d6", rep)
        self.assertIn("--- transcript tail", rep)
        self.assertIn("make test", self.run_cli("report", str(busy)).stdout)
        r = self.run_cli("cancel", str(busy))
        self.assertEqual(r.returncode, 1)
        self.assertIn("interrupt", r.stderr)
        self.assertEqual(self.run_cli("cancel", str(waiting)).returncode, 0)
        self.assertEqual(devwork.get(waiting)["state"], "cancelled")
        r = self.run_cli("interrupt", str(busy), "--wait", "0", "--why", "wrong branch")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("interrupt recorded", r.stdout)
        self.assertIn("wrong branch", devwork.get(busy)["interrupt_by"])
        r = self.run_cli("followup", str(done), "now", "push", "it")
        self.assertEqual(r.returncode, 0, r.stderr)
        aid = int(re.search(r"follow-up #(\d+)", r.stdout).group(1))
        row = approvals.get(aid)
        self.assertEqual((row["kind"], row["state"]), ("agent.followup", "pending"))
        self.assertEqual(json.loads(row["payload"])["request"], "now push it")
        approvals.decide(aid, approvals.DENIED, by="test")     # leave no pending card behind
        self.assertEqual(self.run_cli("followup", "999999", "x").returncode, 1)


if __name__ == "__main__":
    unittest.main()
