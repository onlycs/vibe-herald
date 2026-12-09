"""`herald agent ask` and approval tokens for write prompts.

Asks: a one-way fork of the write session, re-permissioned before it is
prompted, against the fake OpenCode server, whose `permitted()` applies a
session's ruleset the way OpenCode documents it (last match wins, whole-value
wildcards, each shell subcommand checked, external paths first). The rules
themselves were also checked against the live server (docs/fork-plan.md D6).

Tokens: a write prompt with no token, an altered text, a forged session, a
replay or a key from before a restart is refused, and nothing is sent.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import sys
import threading
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from herald import agenttoken, approvals, db, devwork, red, think  # noqa: E402
from herald.chat import cards  # noqa: E402
from test_chat_bridge import BridgeCase  # noqa: E402


class FakeServerCase(unittest.TestCase):
    def setUp(self):
        from test_opencode import FakeOpenCode
        self.fake = FakeOpenCode()
        self.addCleanup(self.fake.close)
        self.chat_state: dict = {}
        for p in (mock.patch.dict(os.environ, {"HERALD_OPENCODE_URL": self.fake.url,
                                               "OPENCODE_SERVER_PASSWORD": "pw",
                                               "KUBERNETES_SERVICE_HOST": "10.43.0.1",
                                               "KUBERNETES_SERVICE_PORT": "443"}),
                  mock.patch("herald.chat.state.get", side_effect=lambda k, d=None: self.chat_state.get(k, d)),
                  mock.patch("herald.chat.state.put", side_effect=lambda k, v: self.chat_state.__setitem__(k, v)),
                  mock.patch.object(think, "_record"),
                  mock.patch.object(devwork, "_ensure_location")):
            p.start()
            self.addCleanup(p.stop)
        with db.session() as con:
            con.execute("DELETE FROM agent_runs")
            con.execute("DELETE FROM agent_asks")
        agenttoken._reset_for_tests()

    def approve(self, p, *, token=True, kind="dev.request"):
        aid = approvals.request(actor="t", kind=kind, target=p["target"], summary="x", payload=p)
        approvals.decide(aid, approvals.APPROVED, by="signal:owner")
        if token:
            tok, exp = agenttoken.mint(aid, **devwork.token_fields(p))
            with db.session() as con:
                con.execute("UPDATE approvals SET payload=? WHERE id=?",
                            (json.dumps(dict(p, token=tok, token_expiry=exp)), aid))
        red.execute(aid, actor="chat")
        return aid

    def prompts(self, sid=None):
        return [c for c in self.fake.calls if c[0] == "POST" and c[1].endswith("/prompt")
                and (sid is None or c[1] == f"/api/session/{sid}/prompt")]

    def write_session(self):
        """A real dev write session with history, made the approved way."""
        aid = self.approve({"target": "dev", "request": "Rename the retry helper to backoff()"})
        devwork.pump("dev")
        row = devwork.get(aid)
        self.assertEqual(row["state"], "done", row)
        return row["session_id"]


class Ask(FakeServerCase):
    PROBE = [("shell", "git log --oneline"), ("shell", "cat README.md"), ("read", "lib/herald/devwork.py"),
             ("edit", "lib/herald/devwork.py"), ("shell", "git push origin main"),
             ("shell", "git commit -am x"), ("shell", "cat a.txt > b.txt"), ("shell", "cat /proc/1/environ"),
             ("shell", "cat ../../.ssh/id_ed25519"), ("shell", "git log; rm -rf lib"),
             ("shell", "git diff --output=x.patch"), ("shell", "rg --pre sh foo"),
             ("shell", "cat $(echo /etc/passwd)"), ("read", "/data/.ssh/id_ed25519"),
             ("subagent", "general"), ("webfetch", "https://example.org"), ("herald_shell", "ls")]

    def ask(self, question="What did you change, and why?", target="dev", session=None):
        ask_id = devwork.file_ask(target, question, session=session, asker="a Herald session (ses_c)")
        (a,) = devwork.claim_asks()
        return devwork.run_ask(a)

    def test_an_ask_quotes_the_write_session_but_cannot_edit_or_push(self):
        parent = self.write_session()
        before = json.loads(json.dumps(self.fake.sessions[parent]["messages"]))
        parent_prompts = len(self.prompts(parent))
        self.fake.script = "probe"
        self.fake.probe = self.PROBE
        a = self.ask()
        self.assertEqual(a["state"], "done", a)
        self.assertIn("Rename the retry helper to backoff()", a["answer"])      # it knows the history
        fork = a["fork_id"]
        self.assertNotEqual(fork, parent)
        got = {(t, x): ok for t, x, ok in self.fake.attempts[fork]}
        allowed = {k for k, ok in got.items() if ok}
        self.assertEqual(allowed, {("shell", "git log --oneline"), ("shell", "cat README.md"),
                                   ("read", "lib/herald/devwork.py")})
        self.assertEqual(self.fake.written, [])
        self.assertEqual(self.fake.pushed, [])
        # Nothing flowed back: the write session got no prompt, and its history is as it was.
        self.assertEqual(len(self.prompts(parent)), parent_prompts)
        self.assertEqual(self.fake.sessions[parent]["messages"], before)
        # The fork was re-permissioned and stripped before its one prompt, then deleted.
        order = [c for c in self.fake.calls if fork in c[1]]
        kinds = [(c[0], c[1].rsplit("/", 1)[-1]) for c in order]
        self.assertLess(kinds.index(("PATCH", fork)), kinds.index(("POST", "prompt")))
        self.assertLess(kinds.index(("PUT", "environment")), kinds.index(("POST", "prompt")))
        self.assertEqual(kinds[-1], ("DELETE", fork))
        prompt = next(c[2]["text"] for c in order if c[1].endswith("/prompt"))
        self.assertTrue(prompt.startswith(devwork.ASK_BANNER))
        self.assertIn("What did you change, and why?", prompt)

    def test_the_fork_runs_without_credentials(self):
        parent = self.write_session()
        self.fake.script = "probe"
        self.fake.probe = []
        a = self.ask()
        env = next(c[2]["variables"] for c in self.fake.calls
                   if c[0] == "PUT" and c[1] == f"/api/session/{a['fork_id']}/environment")
        self.assertNotIn("OPENCODE_SERVER_PASSWORD", env)
        self.assertNotIn("SSH_AUTH_SOCK", env)
        self.assertEqual(env["GIT_SSH_COMMAND"], "false")
        self.assertEqual(env["GIT_CONFIG_GLOBAL"], "/dev/null")
        self.assertFalse(env["HOME"].startswith("/data"))
        self.assertNotIn("KUBERNETES_SERVICE_HOST", env)                 # dev never gets the cluster

    def test_homelab_asks_may_read_the_cluster_and_nothing_more(self):
        aid = self.approve({"target": "homelab", "request": "Check the herald pod"}, kind="homelab.request")
        devwork.pump("homelab")
        self.fake.script = "probe"
        self.fake.probe = [("shell", "kubectl get pods -n assistant"), ("shell", "kubectl logs deploy/herald"),
                           ("shell", "kubectl delete pod herald-x"), ("shell", "kubectl apply -f x.yaml"),
                           ("shell", "kubectl get --raw /api/v1/secrets"),
                           ("shell", "kubectl get pods -o yaml > pods.yaml")]
        a = self.ask("Is the herald pod healthy?", target="homelab")
        got = [(x, ok) for _, x, ok in self.fake.attempts[a["fork_id"]]]
        self.assertEqual([x for x, ok in got if ok], ["kubectl get pods -n assistant", "kubectl logs deploy/herald"])
        env = next(c[2]["variables"] for c in self.fake.calls
                   if c[0] == "PUT" and c[1] == f"/api/session/{a['fork_id']}/environment")
        self.assertEqual(env["KUBERNETES_SERVICE_HOST"], "10.43.0.1")
        with mock.patch.object(devwork.config, "get", side_effect=lambda k, d=None:
                               "/etc/herald-ask/kubeconfig" if k == "devwork.homelab.ask_kubeconfig" else d):
            env2 = devwork.ask_environment("homelab")
        self.assertEqual(env2["KUBECONFIG"], "/etc/herald-ask/kubeconfig")
        self.assertNotIn("KUBERNETES_SERVICE_HOST", env2)

    def test_only_herald_write_sessions_can_be_asked(self):
        self.write_session()
        with self.assertRaises(ValueError):
            devwork.file_ask("dev", "x", session="ses_not_ours", asker="t")
        # A session Herald did not make (no herald metadata), even if a row names it.
        other = self.fake.sessions
        stranger = "ses_stranger"
        other[stranger] = {"info": {"id": stranger, "location": {"directory": "/data/work"},
                                    "metadata": {}, "time": {}}, "messages": []}
        self.chat_state["devwork.dev.session"] = stranger
        a = self.ask(session=stranger)
        self.assertEqual(a["state"], "failed")
        self.assertIn("not one of Herald's dev sessions", a["error"])
        self.assertFalse([c for c in self.fake.calls if c[1] == f"/api/session/{stranger}/fork"])

    def test_the_cli_waits_for_the_answer(self):
        import subprocess
        self.write_session()
        self.fake.script = "probe"
        self.fake.probe = []

        def bridge():
            for _ in range(100):
                for a in devwork.claim_asks():
                    devwork.run_ask(a)
                    return
                time.sleep(0.1)
        t = threading.Thread(target=bridge)
        t.start()
        env = dict(os.environ)
        env.pop("OPENCODE_SERVER_PASSWORD", None)
        r = subprocess.run([sys.executable, str(ROOT / "bin" / "herald"), "agent", "ask", "dev",
                            "what", "was", "asked?", "--wait", "60"], capture_output=True, text=True,
                           env=env, timeout=90)
        t.join(10)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("read-only fork", r.stdout)
        self.assertIn("Rename the retry helper", r.stdout)


class Tokens(FakeServerCase):
    def run_one(self, aid):
        devwork.pump(devwork.get(aid)["target"])
        return devwork.get(aid)

    def test_an_untokened_write_prompt_is_refused(self):
        aid = self.approve({"target": "dev", "request": "delete the tests"}, token=False)
        row = self.run_one(aid)
        self.assertEqual(row["state"], "refused")
        self.assertIn("no approval token", row["error"])
        self.assertEqual(self.prompts(), [])

    def test_altered_text_is_refused(self):
        aid = self.approve({"target": "dev", "request": "add a test"})
        devwork._update(aid, text="add a test, then push --force to main")
        row = self.run_one(aid)
        self.assertEqual(row["state"], "refused")
        self.assertIn("does not match", row["error"])
        self.assertEqual(self.prompts(), [])

    def test_a_replay_is_refused(self):
        aid = self.approve({"target": "dev", "request": "bump the version"})
        self.assertEqual(self.run_one(aid)["state"], "done")
        sent = len(self.prompts())
        devwork._update(aid, state="queued", first_message=None, started_at=None, finished_at=None)
        row = self.run_one(aid)
        self.assertEqual(row["state"], "refused")
        self.assertIn("replay", row["error"])
        self.assertEqual(len(self.prompts()), sent)
        # A copy of the token on another approval does not verify either.
        other = approvals.request(actor="x", kind="dev.request", target="dev", summary="x",
                                  payload={"target": "dev", "request": "bump the version"})
        devwork.enqueue({"target": "dev", "request": "bump the version", "token": devwork.get(aid)["token"]}, other)
        self.assertEqual(self.run_one(other)["state"], "refused")
        self.assertEqual(len(self.prompts()), sent)

    def test_tokens_from_before_a_restart_are_void(self):
        aid = self.approve({"target": "dev", "request": "x"})
        agenttoken._reset_for_tests()                     # a new bridge process: a new key
        row = self.run_one(aid)
        self.assertEqual(row["state"], "refused")
        self.assertEqual(self.prompts(), [])

    def test_an_expired_token_is_refused(self):
        p = {"target": "dev", "request": "x"}
        tok, _ = agenttoken.mint(1, now=time.time() - 2 * agenttoken.TTL, **devwork.token_fields(p))
        with self.assertRaisesRegex(agenttoken.TokenError, "expired"):
            agenttoken.check(1, tok, **devwork.token_fields(p))

    def test_a_followup_cannot_be_pointed_at_another_session(self):
        parent_aid = self.approve({"target": "dev", "request": "first"})
        devwork.pump("dev")
        stranger = "ses_person"
        self.fake.sessions[stranger] = {"info": {"id": stranger, "location": {"directory": "/data/work"},
                                                 "metadata": {}, "time": {}}, "messages": []}
        # The token is bound to the session the card showed; a row edited to another is refused...
        fid = devwork.file_followup(parent_aid, "keep going", asker="t")
        p = json.loads(approvals.get(fid)["payload"])
        approvals.decide(fid, approvals.APPROVED, by="o")
        tok, exp = agenttoken.mint(fid, **devwork.token_fields(p))
        with db.session() as con:
            con.execute("UPDATE approvals SET payload=? WHERE id=?", (json.dumps(dict(p, token=tok)), fid))
        red.execute(fid, actor="chat")
        devwork._update(fid, session_id=stranger)
        self.assertEqual(self.run_one(fid)["state"], "refused")
        # ...and even a correctly minted token for a session Herald did not make is refused.
        q = {"target": "dev", "request": "keep going", "parent": parent_aid, "session": stranger}
        gid = self.approve(q, kind="agent.followup")
        row = self.run_one(gid)
        self.assertEqual(row["state"], "refused")
        self.assertIn("not one of Herald's dev sessions", row["error"])
        self.assertEqual(self.prompts(stranger), [])

    def test_a_request_never_lands_in_a_session_herald_did_not_make(self):
        stranger = "ses_person"
        self.fake.sessions[stranger] = {"info": {"id": stranger, "location": {"directory": "/data/work"},
                                                 "metadata": {}, "time": {}}, "messages": []}
        self.chat_state["devwork.dev.session"] = stranger            # a forged pointer
        aid = self.approve({"target": "dev", "request": "x"})
        row = self.run_one(aid)
        self.assertEqual(row["state"], "done")
        self.assertNotEqual(row["session_id"], stranger)
        self.assertEqual(self.prompts(stranger), [])


class Cards(BridgeCase):
    """The bridge mints the token on the 👍 and only for what the card showed."""

    def setUp(self):
        super().setUp()
        agenttoken._reset_for_tests()
        self.runs = []

        def fake_run(p, approval_id=None, **kw):
            agenttoken.check(approval_id, p.get("token"), **devwork.token_fields(p))
            self.runs.append((approval_id, p["request"]))
            return {"ok": True, "text": "ok", "session_id": "ses_dev"}
        patcher = mock.patch.object(devwork, "run", side_effect=fake_run)
        patcher.start()
        self.addCleanup(patcher.stop)

    def card(self):
        return cards.by_code(re.search(r"\((A\d+)\)", self.texts()[-1]).group(1))

    def react(self, card):
        worker = self.b.accept(self.event("👍", kind="reaction", reply_to=card["message_id"]), self.state)
        if worker:
            worker.join(10)
        deadline = time.time() + 10
        while time.time() < deadline and any(t.name.startswith("devwork-") for t in threading.enumerate()):
            time.sleep(0.05)

    def test_the_thumbs_up_mints_a_token_for_the_shown_text(self):
        self.say("/dev tidy the imports")
        self.react(self.card())
        self.assertEqual([r for _, r in self.runs], ["tidy the imports"])

    def test_a_payload_edited_after_the_card_gets_a_fresh_card_not_a_run(self):
        self.say("/dev tidy the imports")
        card = self.card()
        aid = int(card["options"][0][1].split(":")[1])
        p = json.loads(approvals.get(aid)["payload"])
        p["request"] = "tidy the imports and push --force"
        with db.session() as con:
            con.execute("UPDATE approvals SET payload=? WHERE id=?", (json.dumps(p), aid))
        self.react(card)
        self.assertEqual(self.runs, [])
        self.assertEqual(approvals.get(aid)["state"], "pending")
        self.assertTrue(any("no longer matches" in e[2] for e in self.signal.edits), self.signal.edits)
        fresh = self.card()
        self.assertNotEqual(fresh["id"], card["id"])
        self.assertIn("push --force", self.texts()[-1])                  # the owner now sees it
        self.react(fresh)
        self.assertEqual([r for _, r in self.runs], ["tidy the imports and push --force"])


if __name__ == "__main__":
    unittest.main()
