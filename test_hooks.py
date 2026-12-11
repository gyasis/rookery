#!/usr/bin/env python3
"""Rookery hooks, US4 (T033): session-start and prompt hooks, plus the Stop idle write.

    python3 -m unittest test_hooks -v

Each hook runs as a subprocess: `python3 rookery_cli.py hook <name> --project p`, JSON on stdin.
Contract: specs/001-rookery-init-turn-block/contracts/cli-and-hooks.md; research D7, D8, D9, D16, D20, D23.
Every ROOKERY_* and CLAUDE_* variable is scrubbed from the child env; each case sets only what it needs.
Tests use a temp ROOKERY_DB, HOME and ROOKERY_ROOT and never touch the real database.
Every hook call must exit 0 with empty stderr (D16).
"""
import json
import os
import sqlite3
import subprocess
import sys
import statistics
import tempfile
import time
import unittest
import unittest.mock as mock
import io
import contextlib
import cli_hook

import rookery as R
import rookery_identity as RI
import turn_block as TB

HERE = os.path.dirname(os.path.abspath(__file__))
CLI = os.path.join(HERE, "rookery_cli.py")


class Base(unittest.TestCase):
    def setUp(self):
        self._saved = {k: os.environ.get(k) for k in ("ROOKERY_DB", "ROOKERY_ROOT", "HOME", "ROOKERY_WAKE")}
        os.environ["ROOKERY_WAKE"] = "off"   # no real detached wake child from non-wake tests
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, "root")
        os.makedirs(self.root)
        self.db = os.path.join(self.tmp.name, "t.db")
        os.environ["HOME"] = self.tmp.name
        os.environ["ROOKERY_DB"] = self.db
        os.environ["ROOKERY_ROOT"] = self.root
        self.conn = TB.open_db()
        self.alpha = RI.new_session(self.conn, name="alpha")
        self.me = RI.new_identity(self.conn, self.alpha["session_id"], "me")
        self.researcher = RI.new_identity(self.conn, self.alpha["session_id"], "researcher")
        self.swe = RI.new_identity(self.conn, self.alpha["session_id"], "swe")

    def tearDown(self):
        self.conn.close()
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    # helpers
    def env(self, session=True, node=True, **extra):
        env = {k: v for k, v in os.environ.items()
               if not (k.startswith("ROOKERY_") or k.startswith("CLAUDE_"))}
        env.update(HOME=self.tmp.name, ROOKERY_DB=self.db, ROOKERY_ROOT=self.root)
        env.pop("HERDR_PANE_ID", None)
        env.pop("HERDR_WORKSPACE_ID", None)
        env.pop("TMUX_PANE", None)
        if session:
            env["ROOKERY_SESSION"] = "alpha"
        if node:
            env["ROOKERY_NODE"] = self.me["agent_id"]
        env["ROOKERY_WAKE"] = "off"
        env.update(extra)
        return env

    def hook(self, name, payload=None, env=None):
        out = subprocess.run(
            [sys.executable, CLI, "hook", name, "--project", "p"],
            input=json.dumps(payload if payload is not None else {}),
            capture_output=True, text=True, env=env if env is not None else self.env(),
            cwd=HERE, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stderr, "")
        return out.stdout

    def ws(self, name="me"):
        return os.path.join(self.root, "agents", "alpha", name)

    def turn_file(self, name="me"):
        return os.path.join(self.ws(name), "state", "turn.json")

    def turn_state(self, name="me"):
        with open(self.turn_file(name)) as fh:
            return json.load(fh)["state"]

    def snapshot(self):
        c = sqlite3.connect(self.db)
        try:
            return {t: c.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall()
                    for t in ("nodes", "identities", "inbox")}
        finally:
            c.close()

    def mail(self, sender, recipient=None, task="TASK-12", status=None):
        recipient = recipient or self.me
        body = json.dumps({"to": recipient["name"], "kind": "ask", "task": task,
                           "say": "SECRET-BODY-TEXT"})
        mid = R.send(self.conn, sender["agent_id"], recipient["agent_id"], body,
                     topic=task, hold=False, session_id=self.alpha["session_id"])
        if status:
            self.conn.execute("UPDATE inbox SET status=? WHERE id=?", (status, mid))
            self.conn.commit()
        return mid

    def handoff(self, text="HANDOFF-MARKER: pick up the schema work."):
        d = os.path.join(self.ws(), "runs", "TASK-9")
        os.makedirs(d)
        with open(os.path.join(d, "HANDOFF.md"), "w") as fh:
            fh.write(text + "\n")

    def failed_block(self, task="TASK-12", fname=None):
        d = os.path.join(self.root, "postmaster", "outbox", "alpha", "me", "failed")
        os.makedirs(d, exist_ok=True)
        fname = fname or f"{task}-block.json"
        with open(os.path.join(d, fname + ".result.json"), "w") as fh:
            json.dump({"task": task, "outcome": "send-failed", "msg_id": None,
                       "reason": "db down"}, fh)
        return os.path.join(d, fname)

    def log_lines(self):
        p = os.path.join(self.root, "logs", "turn-block.jsonl")
        if not os.path.exists(p):
            return []
        with open(p) as fh:
            return [json.loads(x) for x in fh if x.strip()]


class NoSessionTests(Base):
    def test_no_session_prints_nothing_and_changes_no_table(self):
        before = self.snapshot()
        env = self.env(session=False, node=False)
        for name in ("session-start", "prompt", "stop"):
            out = self.hook(name, {"source": "startup", "session_id": "c1",
                                   "last_assistant_message": "x"}, env=env)
            self.assertEqual(out, "", name)
        self.assertEqual(self.snapshot(), before)

    def test_no_session_writes_no_turn_json(self):
        env = self.env(session=False, node=False)
        for name in ("session-start", "prompt", "stop"):
            self.hook(name, {"source": "startup", "session_id": "c1",
                             "last_assistant_message": "x"}, env=env)
        found = [os.path.join(d, f) for d, _, fs in os.walk(self.root)
                 for f in fs if f == "turn.json"]
        self.assertEqual(found, [])

    def test_no_session_match_logs_exactly_one_line_and_writes_no_other_file(self):
        """Q3 (2026-10-16): print nothing; write only one `no-session` log line."""
        for name in ("session-start", "prompt", "stop"):
            import shutil
            shutil.rmtree(self.root)
            os.makedirs(self.root)
            env = self.env(session=False, node=False, HERDR_WORKSPACE_ID="w-unmatched")
            before = self.snapshot()
            out = self.hook(name, {"source": "startup", "session_id": "c1",
                                   "last_assistant_message": "x"}, env=env)
            self.assertEqual(out, "", name)
            self.assertEqual(self.snapshot(), before, name)
            files = sorted(os.path.relpath(os.path.join(d, f), self.root)
                           for d, _, fs in os.walk(self.root) for f in fs)
            self.assertEqual(files, [os.path.join("logs", "turn-block.jsonl")], name)
            lines = self.log_lines()
            self.assertEqual([x.get("event") for x in lines], ["no-session"], (name, lines))


class SessionStartTests(Base):
    def start(self, source="startup", env=None, **extra):
        return self.hook("session-start", dict({"source": source, "session_id": "c1"}, **extra),
                         env=env)

    def test_identity_handoff_unread_in_order(self):
        self.handoff()
        self.mail(self.researcher)
        self.mail(self.swe)
        out = self.start()
        ident = (f"[rookery] You are me ({self.me['agent_id']}) in Rookery session "
                 f"alpha.")
        self.assertTrue(out.startswith(ident + "\n"), out)
        i_h = out.index("HANDOFF-MARKER")
        i_u = out.index("unread")
        self.assertTrue(len(ident) < i_h < i_u, out)
        self.assertEqual(out.splitlines()[-1].count("unread"), 1, out)
        self.assertNotIn("SECRET-BODY-TEXT", out)

    def test_session_start_resets_a_busy_state_and_logs_state_reset(self):
        os.makedirs(os.path.dirname(self.turn_file()), exist_ok=True)
        with open(self.turn_file(), "w") as fh:
            json.dump({"state": "busy", "since": 1}, fh)
        self.start()
        self.assertEqual(self.turn_state(), "idle")
        ev = [x for x in self.log_lines() if x.get("outcome") == "state-reset"]
        self.assertEqual(len(ev), 1, self.log_lines())
        self.assertEqual(ev[0]["reason"], "session-start")
        self.assertEqual(ev[0]["name"], "me")

    def test_compact_and_resume_leave_a_busy_state(self):
        for source in ("compact", "resume"):
            with self.subTest(source=source):
                os.makedirs(os.path.dirname(self.turn_file()), exist_ok=True)
                with open(self.turn_file(), "w") as fh:
                    json.dump({"state": "busy", "since": 1}, fh)
                self.start(source=source)
                self.assertEqual(self.turn_state(), "busy")
        self.assertEqual([x for x in self.log_lines() if x.get("outcome") == "state-reset"], [])

    def test_clear_and_missing_source_reset_busy(self):
        for payload in ({"source": "clear", "session_id": "c1"}, {"session_id": "c1"}):
            with self.subTest(payload=payload):
                os.makedirs(os.path.dirname(self.turn_file()), exist_ok=True)
                with open(self.turn_file(), "w") as fh:
                    json.dump({"state": "busy", "since": 1}, fh)
                self.hook("session-start", payload)
                self.assertEqual(self.turn_state(), "idle")

    def test_state_reset_is_logged_only_when_it_was_busy(self):
        self.start()
        self.assertEqual(self.turn_state(), "idle")
        self.assertEqual([x for x in self.log_lines() if x.get("outcome") == "state-reset"], [])

    def test_compact_creates_idle_when_there_is_no_state_file(self):
        self.start(source="compact")
        self.assertEqual(self.turn_state(), "idle")

    def test_prompt_hook_stores_transcript_path(self):
        self.hook("prompt", {"prompt": "hi", "session_id": "c1", "transcript_path": "/x/y.jsonl"})
        with open(self.turn_file()) as fh:
            doc = json.load(fh)
        self.assertEqual(doc["state"], "busy")
        self.assertEqual(doc["transcript"], "/x/y.jsonl")
        self.hook("prompt", {"prompt": "hi", "session_id": "c1"})
        with open(self.turn_file()) as fh:
            self.assertNotIn("transcript", json.load(fh))

    def test_registers_node_as_persistent_pane(self):
        self.start()
        c = sqlite3.connect(self.db)
        try:
            row = c.execute("SELECT kind, lifecycle FROM nodes WHERE node_id=?",
                            (self.me["agent_id"],)).fetchone()
        finally:
            c.close()
        self.assertEqual(row, ("pane", "persistent"))

    def test_appends_two_export_lines_to_claude_env_file(self):
        ef = os.path.join(self.tmp.name, "claude-env.sh")
        with open(ef, "w") as fh:
            fh.write("export PRE=1\n")
        self.start(env=self.env(CLAUDE_ENV_FILE=ef))
        with open(ef) as fh:
            lines = fh.read().splitlines()
        self.assertEqual(lines[0], "export PRE=1")
        self.assertEqual(lines[1:], [f"export ROOKERY_SESSION={self.alpha['session_id']}",
                                     f"export ROOKERY_NODE={self.me['agent_id']}"])

    def test_no_env_file_is_fine(self):
        out = self.start()
        self.assertIn("[rookery] You are me", out)

    def test_compact_prints_same_text(self):
        self.handoff()
        self.mail(self.researcher)
        self.assertEqual(self.start("startup"), self.start("compact"))

    def test_writes_idle(self):
        self.start()
        self.assertEqual(self.turn_state(), "idle")

    def test_creates_identity_from_pane_binding(self):
        """D20: session via ROOKERY_SESSION, no ROOKERY_NODE; the pane binding makes an identity."""
        env = self.env(node=False, HERDR_PANE_ID="pane-77")
        out = self.start(env=env)
        self.assertTrue(out.startswith("[rookery] You are "), out)
        row = self.conn.execute(
            "SELECT i.agent_id, i.name FROM bindings b JOIN identities i ON i.agent_id=b.owner_id "
            "WHERE b.owner_type='identity' AND b.kind='herdr-pane' AND b.value='pane-77'").fetchone()
        self.assertIsNotNone(row)
        self.assertIn(f"({row['agent_id']})", out)
        # the same pane gets the same identity on the next start (compact)
        self.assertEqual(self.start("compact", env=env), out)

    def test_failed_block_line_shown_once(self):
        self.failed_block()
        out = self.start()
        self.assertIn("TASK-12", out)
        self.assertIn("send-failed", out)
        self.assertEqual(self.start().count("send-failed"), 0)


class PromptTests(Base):
    def prompt(self, env=None):
        return self.hook("prompt", {"prompt": "hello", "session_id": "c1"}, env=env)

    def _fill_loop(self, n=11):
        import json as _j
        res = []
        for i in range(n):
            a, b = (self.me, self.researcher) if i % 2 == 0 else (self.researcher, self.me)
            text = "```rookery\n" + _j.dumps({"to": b["name"], "task": "TASK-12", "kind": "status",
                                           "say": "ok", "status": "done"}) + "\n```"
            ctx = {"root": self.root, "session": self.alpha, "identity": a, "adapter": "stop"}
            res.append(TB.dispatch_text(self.conn, text, ctx)["outcome"])
        return res

    def test_human_prompt_resets_loop_counter(self):
        self.assertEqual(self._fill_loop()[-1], "loop-held")
        self.hook("prompt", {"prompt": "please continue", "session_id": "c1"})
        self.assertEqual(self._fill_loop(1)[0], "sent")
        self.assertTrue(any(x.get("outcome") == "loop-reset" for x in self.log_lines()))

    def test_postmaster_push_prompt_does_not_reset(self):
        self.assertEqual(self._fill_loop()[-1], "loop-held")
        self.hook("prompt", {"prompt": "[rookery] new mail for me from researcher about TASK-12. "
                                       "Read it with: rookery inbox", "session_id": "c1"})
        self.assertEqual(self._fill_loop(1)[0], "loop-held")

    def test_prompt_without_text_does_not_reset(self):
        self.assertEqual(self._fill_loop()[-1], "loop-held")
        self.hook("prompt", {"session_id": "c1"})
        self.assertEqual(self._fill_loop(1)[0], "loop-held")

    def test_leading_newline_push_prompt_does_not_reset(self):
        self._fill_loop()
        self.hook("prompt", {"prompt": "\n  [rookery] new mail for me from researcher about T. "
                                       "Read it with: rookery inbox", "session_id": "c1"})
        self.assertEqual(self._fill_loop(1)[0], "loop-held")

    def test_bracketed_paste_push_prompt_does_not_reset(self):
        self._fill_loop()
        self.hook("prompt", {"prompt": "\x1b[200~[rookery] new mail for me from researcher about T. "
                                       "Read it with: rookery inbox\x1b[201~", "session_id": "c1"})
        self.assertEqual(self._fill_loop(1)[0], "loop-held")

    def test_bracketed_paste_human_prompt_resets(self):
        self._fill_loop()
        self.hook("prompt", {"prompt": "\x1b[200~go on\x1b[201~", "session_id": "c1"})
        self.assertEqual(self._fill_loop(1)[0], "sent")

    def test_reset_error_is_logged_and_notice_still_prints(self):
        self._fill_loop()
        self.mail(self.researcher)
        self.conn.execute("CREATE TRIGGER boom BEFORE UPDATE ON loop_counts "
                          "BEGIN SELECT RAISE(ABORT,'boom'); END")
        self.conn.commit()
        out = self.hook("prompt", {"prompt": "human words", "session_id": "c1"})
        self.assertIn("unread", out)
        self.assertTrue(any(x.get("outcome") == "loop-reset-error" for x in self.log_lines()))
        self.assertFalse(any(x.get("outcome") == "hook-error" for x in self.log_lines()))

    def test_zero_unread_prints_nothing(self):
        self.assertEqual(self.prompt(), "")

    def test_two_unread_one_line_with_count_sender_task(self):
        self.mail(self.researcher)
        self.mail(self.researcher)
        before = self.snapshot()["inbox"]
        out = self.prompt()
        self.assertEqual(len(out.strip().splitlines()), 1, out)
        for needle in ("[rookery]", "2", "researcher", "TASK-12", "rookery inbox"):
            self.assertIn(needle, out)
        self.assertNotIn("SECRET-BODY-TEXT", out)
        self.assertEqual(self.snapshot()["inbox"], before)      # no status changes
        self.assertEqual(self.prompt(), out)                    # still unread, shown again

    def test_held_and_quarantined_are_not_unread(self):
        self.mail(self.researcher, status="held")
        self.mail(self.researcher, status="quarantined")
        self.assertEqual(self.prompt(), "")

    def test_failed_block_notice_once(self):
        path = self.failed_block()
        out = self.prompt()
        lines = out.strip().splitlines()
        self.assertEqual(len(lines), 1, out)
        for needle in ("[rookery]", "TASK-12", "send-failed"):
            self.assertIn(needle, lines[0])
        self.assertIn(os.path.dirname(path), lines[0])
        self.assertEqual(self.prompt(), "")                     # FR-037, D23
        seen = os.path.join(self.ws(), "state", "failed-seen.json")
        self.assertTrue(os.path.exists(seen))

    def test_second_failed_block_is_new(self):
        self.failed_block("TASK-12")
        self.prompt()
        self.failed_block("TASK-13")
        out = self.prompt()
        self.assertIn("TASK-13", out)
        self.assertNotIn("TASK-12", out)

    def test_writes_busy(self):
        self.prompt()
        self.assertEqual(self.turn_state(), "busy")


class StopTests(Base):
    def test_stop_with_unread_prints_nothing_and_writes_idle(self):
        self.mail(self.researcher)
        before = self.snapshot()["inbox"]
        out = self.hook("stop", {"last_assistant_message": "Done, no block here."})
        self.assertEqual(out, "")                               # FR-017: never blocks
        self.assertEqual(self.turn_state(), "idle")
        self.assertEqual(self.snapshot()["inbox"], before)

    def test_idle_write_failure_still_dispatches_one_outcome(self):
        # A failed idle write never blocks the stop and adds no second outcome line.
        os.makedirs(self.ws(), exist_ok=True)
        with open(os.path.join(self.ws(), "state"), "w") as fh:
            fh.write("not a directory")
        before = len(self.log_lines())
        out = self.hook("stop", {"last_assistant_message": "Done, no block here."})
        self.assertEqual(out, "")
        new = self.log_lines()[before:]
        self.assertEqual([x.get("outcome") for x in new if "outcome" in x], ["no-block"], new)
        self.assertTrue(any(x.get("event") == "idle-write-failed" for x in new), new)

    def test_prompt_then_stop_flips_state(self):
        self.hook("prompt", {"prompt": "go"})
        self.assertEqual(self.turn_state(), "busy")
        self.hook("stop", {"last_assistant_message": "ok"})
        self.assertEqual(self.turn_state(), "idle")


class HookErrorTests(Base):
    def test_exception_in_hook_exits_zero_with_one_log_line(self):
        """Method: put a regular FILE where the identity's state/ directory belongs, so the
        turn.json write fails with NotADirectoryError/FileExistsError inside the hook."""
        os.makedirs(self.ws(), exist_ok=True)
        with open(os.path.join(self.ws(), "state"), "w") as fh:
            fh.write("not a directory")
        before = len(self.log_lines())
        out = self.hook("prompt", {"prompt": "hello", "session_id": "c1"})
        self.assertEqual(out, "")
        new = self.log_lines()[before:]
        self.assertEqual(len(new), 1, new)
        self.assertIn("error", json.dumps(new[0]).lower())

    def test_session_start_exception_exits_zero(self):
        os.makedirs(self.ws(), exist_ok=True)
        with open(os.path.join(self.ws(), "state"), "w") as fh:
            fh.write("not a directory")
        before = len(self.log_lines())
        self.hook("session-start", {"source": "startup", "session_id": "c1"})
        # resolve audit events (e.g. `bound`) are separate; exactly one hook-error line
        self.assertEqual(len([x for x in self.log_lines()[before:]
                              if x.get("outcome") == "hook-error"]), 1)


class InboxTests(Base):
    """T034 (FR-031): `rookery inbox` / `rookery peek` as subprocesses."""

    def setUp(self):
        super().setUp()
        self.other = RI.new_identity(self.conn, self.alpha["session_id"], "other")
        self.beta = RI.new_session(self.conn, name="beta")
        self.bme = RI.new_identity(self.conn, self.beta["session_id"], "bme")
        self.m_me = self.mail(self.researcher, self.me, task="TASK-1")
        self.m_me2 = self.mail(self.swe, self.me, task="TASK-2")
        self.m_other = self.mail(self.researcher, self.other, task="TASK-3")
        self.m_beta = R.send(self.conn, self.researcher["agent_id"], self.bme["agent_id"],
                             json.dumps({"say": "BETA-BODY"}), topic="TASK-4", hold=False,
                             session_id=self.beta["session_id"])

    def cli(self, *argv, env=None):
        return subprocess.run([sys.executable, CLI, *argv], capture_output=True, text=True,
                              env=env if env is not None else self.env(), cwd=HERE, timeout=30)

    def statuses(self):
        c = sqlite3.connect(self.db)
        try:
            return {r[0]: (r[1], r[2]) for r in
                    c.execute("SELECT id, status, delivered FROM inbox")}
        finally:
            c.close()

    def test_inbox_lists_only_my_mail_and_ack_marks_it_read(self):
        out = self.cli("inbox", "--json")
        self.assertEqual(out.returncode, 0, out.stderr)
        obj = json.loads(out.stdout)
        self.assertEqual(obj["agent_id"], self.me["agent_id"])
        self.assertEqual(sorted(m["id"] for m in obj["messages"]),
                         sorted([self.m_me, self.m_me2]))
        self.assertEqual(sorted(obj["ids"]), sorted([self.m_me, self.m_me2]))
        st = self.statuses()
        for mid in (self.m_me, self.m_me2):
            self.assertEqual(st[mid][0], "pending")
        self.assertEqual(st[self.m_other][0], "pending")
        self.assertEqual(st[self.m_beta][0], "pending")
        self.assertEqual(json.loads(self.cli("inbox", "--json").stdout)["count"], 2)
        self.assertEqual(self.cli("ack", *map(str, obj["ids"])).returncode, 0)
        st = self.statuses()
        for mid in (self.m_me, self.m_me2):
            self.assertEqual(st[mid], ("done", 1))
        self.assertEqual(st[self.m_other][0], "pending")
        again = json.loads(self.cli("inbox", "--json").stdout)
        self.assertEqual(again["count"], 0)

    def test_peek_lists_same_mail_and_changes_nothing(self):
        before = self.snapshot()
        out = self.cli("peek", "--json")
        self.assertEqual(out.returncode, 0, out.stderr)
        obj = json.loads(out.stdout)
        self.assertEqual(sorted(m["id"] for m in obj["messages"]),
                         sorted([self.m_me, self.m_me2]))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(json.loads(self.cli("peek", "--json").stdout)["count"], 2)

    def test_peek_matches_inbox_listing(self):
        peek = json.loads(self.cli("peek", "--json").stdout)
        inbox = json.loads(self.cli("inbox", "--json").stdout)
        self.assertEqual(inbox.pop("ack"), "rookery ack %d %d" % tuple(inbox.pop("ids")))
        self.assertEqual(peek, inbox)

    def test_neither_accepts_as_or_all(self):
        before = self.snapshot()
        for cmd in ("inbox", "peek"):
            for flag in (("--as", "other"), ("--all",)):
                out = self.cli(cmd, *flag)
                self.assertEqual(out.returncode, 2, (cmd, flag, out.stderr))
                self.assertIn("unrecognized arguments", out.stderr)
        self.assertEqual(self.snapshot(), before)

    def test_each_call_logs_inbox_read_with_agent_and_bindings(self):
        for cmd, peek in (("peek", True), ("inbox", False)):
            n = len(self.log_lines())
            self.assertEqual(self.cli(cmd, "--json").returncode, 0)
            new = [x for x in self.log_lines()[n:] if x.get("event") == "inbox-read"]
            self.assertEqual(len(new), 1, cmd)
            self.assertEqual(new[0]["agent_id"], self.me["agent_id"])
            self.assertIn("bindings", new[0])
            self.assertIs(new[0]["peek"], peek)

    def test_without_session_both_exit_3_with_contract_message(self):
        before = self.snapshot()
        for cmd in ("inbox", "peek"):
            out = self.cli(cmd, env=self.env(session=False, node=False))
            self.assertEqual(out.returncode, 3, out.stderr)
            self.assertIn("No current Rookery session. Set ROOKERY_SESSION or start in a pane "
                          "with a session binding.", out.stderr)
        self.assertEqual(self.snapshot(), before)


class KeepLongBlock(Base):
    """An agent-written block with a say over 1,200 chars, kept (not dispatched): the keep paths
    (db-busy, ended session, unresolved identity) must spill it, not truncate it."""

    def _text(self, say):
        block = {"to": "law-counsel", "task": "TASK-12", "kind": "ask", "say": say,
                 "status": "done"}
        return "Done.\n\n```rookery\n" + json.dumps(block) + "\n```\n"

    def _check_kept(self, kept_file, say):
        with open(kept_file, encoding="utf-8") as fh:
            block = json.load(fh)
        self.assertLessEqual(len(block["say"]), 1200)
        path = block["read"][-1]
        self.assertIn(path, block["say"])
        with open(path, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), say + "\n")

    def test_turn_keep_busy_spills_a_long_block(self):
        import cli_hook
        say = " ".join(f"w{i}" for i in range(600))
        with mock.patch.dict(os.environ, {"ROOKERY_SESSION": "alpha",
                                          "ROOKERY_NODE": self.me["agent_id"]}):
            self.assertTrue(cli_hook._turn_keep_busy(self.root, self._text(say)))
        ws = os.path.join(self.root, "agents", "alpha", "me", "outbox")
        (name,) = os.listdir(ws)
        self._check_kept(os.path.join(ws, name), say)

    def test_keep_ended_spills_a_long_block(self):
        import cli_hook
        say = " ".join(f"x{i}" for i in range(600))
        sess = {"session_id": self.alpha["session_id"], "name": "alpha"}
        with mock.patch.dict(os.environ, {"ROOKERY_SESSION": "alpha",
                                          "ROOKERY_NODE": self.me["agent_id"]}):
            cli_hook._keep_ended(TB, self.root, sess, self.me, self._text(say))
        ws = os.path.join(self.root, "agents", "alpha", "me", "outbox", "failed")
        (name,) = os.listdir(ws)
        self._check_kept(os.path.join(ws, name), say)

    def test_keep_unresolved_spills_a_long_block(self):
        import cli_hook
        say = " ".join(f"y{i}" for i in range(600))
        sess = {"session_id": self.alpha["session_id"], "name": "alpha"}
        cli_hook._keep_unresolved(TB, self.root, sess, self._text(say))
        d = os.path.join(self.root, "unresolved")
        (name,) = os.listdir(d)
        self._check_kept(os.path.join(d, name), say)


if __name__ == "__main__":
    unittest.main()


class SessionStartHardening(Base):
    """Wave-15 audit fixes for the SessionStart hook and the postmaster's SIGTERM exit."""

    def start(self, source="startup", env=None, **extra):
        return self.hook("session-start", dict({"source": source, "session_id": "c1"}, **extra),
                         env=env)

    def env_lines(self, ef):
        with open(ef) as fh:
            return fh.read().splitlines()

    # 1. CLAUDE_ENV_FILE: newline-safe and idempotent
    def test_env_file_without_trailing_newline_keeps_previous_line(self):
        ef = os.path.join(self.tmp.name, "env.sh")
        with open(ef, "w") as fh:
            fh.write("export FOO=1")
        self.start(env=self.env(CLAUDE_ENV_FILE=ef))
        lines = self.env_lines(ef)
        self.assertEqual(lines[0], "export FOO=1")
        self.assertEqual(lines[1:], [f"export ROOKERY_SESSION={self.alpha['session_id']}",
                                     f"export ROOKERY_NODE={self.me['agent_id']}"])

    def test_env_file_not_regrown_by_repeated_starts(self):
        ef = os.path.join(self.tmp.name, "env.sh")
        e = self.env(CLAUDE_ENV_FILE=ef)
        self.start("startup", env=e)
        self.start("compact", env=e)
        self.start("resume", env=e)
        self.assertEqual(len(self.env_lines(ef)), 2, self.env_lines(ef))

    def test_env_file_new_identity_appends_new_pair(self):
        ef = os.path.join(self.tmp.name, "env.sh")
        self.start(env=self.env(CLAUDE_ENV_FILE=ef))
        self.start(env=self.env(CLAUDE_ENV_FILE=ef, ROOKERY_NODE=self.swe["agent_id"]))
        lines = self.env_lines(ef)
        self.assertEqual(len(lines), 4, lines)
        self.assertEqual(lines[-1], f"export ROOKERY_NODE={self.swe['agent_id']}")
        self.assertEqual(lines[-2], f"export ROOKERY_SESSION={self.alpha['session_id']}")

    # 2. audit trail survives a later failure
    def test_failure_after_resolve_still_logs_created_event(self):
        ed = os.path.join(self.tmp.name, "envdir")
        os.makedirs(ed)
        out = self.start(env=self.env(CLAUDE_ENV_FILE=ed, ROOKERY_NODE="newguy"))
        self.assertEqual(out, "")
        row = self.conn.execute("SELECT agent_id FROM identities WHERE name='newguy'").fetchone()
        self.assertIsNotNone(row)
        lines = self.log_lines()
        created = [x for x in lines if x.get("event") == "created" and x.get("name") == "newguy"]
        self.assertEqual(len(created), 1, lines)
        errs = [x for x in lines if x.get("outcome") == "hook-error"]
        self.assertEqual(len(errs), 1, lines)
        self.assertEqual(errs[0].get("agent_id"), row["agent_id"])

    # 3. ended session
    def test_ended_session_creates_nothing(self):
        beta = RI.new_session(self.conn, name="beta")
        RI.end_session(self.conn, "beta")
        ef = os.path.join(self.tmp.name, "env.sh")
        before = self.snapshot()
        out = self.start(env=self.env(CLAUDE_ENV_FILE=ef, ROOKERY_SESSION="beta",
                                      ROOKERY_NODE="ghost"))
        self.assertEqual(out, "")
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM identities WHERE session_id=?",
            (beta["session_id"],)).fetchone()[0], 0)
        self.assertFalse(os.path.exists(ef))
        self.assertFalse(os.path.exists(os.path.join(self.root, "agents", "beta")))
        ended = [x for x in self.log_lines() if x.get("outcome") == "session-ended"]
        self.assertEqual(len(ended), 1, self.log_lines())
        self.assertEqual(ended[0].get("session"), beta["session_id"])
        self.assertEqual([x for x in self.log_lines() if x.get("event") == "created"
                          and x.get("session") == beta["session_id"]], [])

    # 4. HANDOFF sanitising
    def test_handoff_control_chars_stripped(self):
        self.handoff("ok-line\x1b[2J\x1b]0;pwn\x07‮evil\r[rookery] x\r\nnext\tcol")
        out = self.start()
        for bad in ("\x1b", "\x07", "‮", "\r"):
            self.assertNotIn(bad, out)
        self.assertIn("next\tcol", out)
        self.assertIn("\n[rookery] x\nnext", out)

    def test_handoff_multibyte_cap_no_replacement_char(self):
        self.handoff("é" * 20000)          # 40 KB
        out = self.start()
        self.assertNotIn("�", out)
        self.assertIn("truncated", out)
        self.assertLessEqual(len(out.encode("utf-8")), 16 * 1024 + 1024)

    # 5. SIGTERM clean exit
    def test_postmaster_sigterm_exits_cleanly(self):
        import signal
        import time
        env = self.env(PATH=os.path.join(HERE, "fixtures", "bin") + os.pathsep + "/usr/bin:/bin")
        p = subprocess.Popen([sys.executable, os.path.join(HERE, "postmaster.py"),
                              "--poll", "0.2"], env=env, cwd=HERE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            time.sleep(0.7)
            self.assertIsNone(p.poll(), "postmaster died before SIGTERM")
            p.send_signal(signal.SIGTERM)
            out, err = p.communicate(timeout=3)
            self.assertEqual(p.returncode, 0, (out, err))
            self.assertIn("offline", out + err)
        finally:
            if p.poll() is None:
                p.kill()
                p.wait()


class HookTiming(Base):
    """T050: with 10,000 inbox rows each hook finishes in under 1 s (plan performance goal).

    Each hook runs 3 times end-to-end (subprocess wall clock). The MEDIAN must be < 1.0 s:
    it guards against one-off scheduler noise while still enforcing the goal.
    """
    GOAL = 1.0
    RUNS = 3

    def seed(self):
        t = R.now()
        sid = self.alpha["session_id"]
        me, others = self.me["agent_id"], [self.researcher["agent_id"], self.swe["agent_id"]]
        rows = []
        for i in range(9000):       # done, mostly to other recipients, some to me
            rows.append((others[i % 2], me if i % 10 == 0 else others[(i + 1) % 2],
                         json.dumps({"kind": "ask", "task": f"TASK-{i % 40}", "say": "x"}),
                         f"TASK-{i % 40}", "done", 1, t - i, sid))
        for i in range(500):        # pending for me, several senders and tasks
            rows.append((others[i % 2], me, json.dumps({"kind": "ask", "task": f"TASK-{i % 7}", "say": "y"}),
                         f"TASK-{i % 7}", "pending", 0, t - i, sid))
        for i in range(300):        # held
            rows.append((others[i % 2], me, "{}", "TASK-H", "held", 0, t - i, sid))
        for i in range(200):        # quarantined
            rows.append((others[i % 2], me, "{}", "TASK-Q", "quarantined", 0, t - i, sid))
        self.conn.executemany(
            "INSERT INTO inbox(sender, recipient, body, topic, status, delivered, created_at, session_id) "
            "VALUES(?,?,?,?,?,?,?,?)", rows)
        self.conn.commit()
        n = self.conn.execute("SELECT COUNT(*) FROM inbox").fetchone()[0]
        self.assertEqual(n, 10000)

    def median_time(self, name, payload):
        times = []
        for _ in range(self.RUNS):
            t0 = time.monotonic()
            self.hook(name, payload)
            times.append(time.monotonic() - t0)
        return statistics.median(times), times

    def test_each_hook_under_one_second_with_10000_rows(self):
        self.seed()
        with open(os.path.join(HERE, "fixtures", "turns", "valid-ask.txt")) as fh:
            block = fh.read()
        cases = (("session-start", {"source": "startup", "session_id": "c1"}),
                 ("prompt", {"session_id": "c1", "prompt": "hello"}),
                 ("stop", {"session_id": "c1", "last_assistant_message": block}))
        results = {}
        for name, payload in cases:
            results[name] = self.median_time(name, payload)
        report = "; ".join(f"{n}: median {m:.3f}s runs {[round(x, 3) for x in ts]}"
                           for n, (m, ts) in results.items())
        print("\nHookTiming (10,000 rows): " + report)
        for name, (m, _ts) in results.items():
            self.assertLess(m, self.GOAL, f"{name} too slow. {report}")


class NoSessionLogLines(Base):
    """F2: no Rookery env -> write nothing (SC-010); else at most one log line."""

    def _run(self, name, env):
        import shutil
        shutil.rmtree(self.root)
        os.makedirs(self.root)
        out = self.hook(name, {"source": "startup", "session_id": "c1",
                               "last_assistant_message": "x"}, env=env)
        self.assertEqual(out, "", name)
        files = sorted(os.path.relpath(os.path.join(d, f), self.root)
                       for d, _, fs in os.walk(self.root) for f in fs)
        return files, [x.get("event") for x in self.log_lines()]

    def test_no_environment_writes_nothing(self):
        for name in ("session-start", "prompt", "stop"):
            files, events = self._run(name, self.env(session=False, node=False))
            self.assertEqual((files, events), ([], []), name)

    def test_unknown_session_logs_exactly_one_line(self):
        for name in ("session-start", "prompt", "stop"):
            files, events = self._run(name, self.env(node=False, ROOKERY_SESSION="nope"))
            self.assertEqual(events, ["unknown-session"], name)
            self.assertEqual(files, [os.path.join("logs", "turn-block.jsonl")], name)

    def test_unmatched_binding_logs_exactly_one_no_session_line(self):
        for name in ("session-start", "prompt", "stop"):
            files, events = self._run(name, self.env(
                session=False, node=False, HERDR_WORKSPACE_ID="w-unmatched"))
            self.assertEqual(events, ["no-session"], name)
            self.assertEqual(files, [os.path.join("logs", "turn-block.jsonl")], name)


class EndedSessionStop(Base):
    """F1: the Stop hook sends nothing from an ended session and keeps the block."""

    BLOCK = ("done.\n```rookery\n" + json.dumps({
        "to": "researcher", "task": "TASK-12", "kind": "ask", "say": "hello",
        "status": "in-progress"}) + "\n```\n")

    def test_stop_in_ended_session_keeps_block_and_sends_nothing(self):
        RI.end_session(self.conn, "alpha")
        before = self.snapshot()
        out = self.hook("stop", {"last_assistant_message": self.BLOCK})
        self.assertEqual(out, "")
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(os.path.exists(self.turn_file()))
        failed = os.path.join(self.ws(), "outbox", "failed")
        self.assertEqual(len(os.listdir(failed)), 1)
        ev = [x for x in self.log_lines() if x.get("outcome") == "session-ended"]
        self.assertEqual(len(ev), 1, self.log_lines())
        self.assertEqual(ev[0].get("adapter"), "stop")


class RaceSessionEnded(Base):
    """F3: resolve(create=True) raises SessionEnded after the pre-check passed."""

    def _boom(self, *a, **k):
        raise RI.SessionEnded("The Rookery session \"alpha\" has ended.")

    def test_session_start_logs_and_prints_nothing(self):
        args = type("A", (), {"project": "p"})()
        with mock.patch.dict(os.environ, {"ROOKERY_SESSION": "alpha"}), \
                mock.patch.object(RI, "resolve", self._boom), \
                mock.patch("sys.stdin", io.StringIO("{}")), \
                contextlib.redirect_stdout(io.StringIO()) as so:
            cli_hook.session_start(args)
        self.assertEqual(so.getvalue(), "")
        ev = [x for x in self.log_lines() if x.get("outcome") == "session-ended"]
        self.assertEqual(len(ev), 1, self.log_lines())
        self.assertFalse([x for x in self.log_lines() if x.get("outcome") == "hook-error"])

    def test_turn_exits_3(self):
        args = type("A", (), {"project": "p", "json": True})()
        stdin = type("S", (), {"buffer": io.BytesIO(b"hello")})()
        with mock.patch.dict(os.environ, {"ROOKERY_SESSION": "alpha"}), \
                mock.patch.object(RI, "resolve", self._boom), \
                mock.patch("sys.stdin", stdin), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaises(SystemExit) as cm:
            cli_hook.turn(args)
        self.assertEqual(cm.exception.code, 3)
        ev = [x for x in self.log_lines() if x.get("outcome") == "session-ended"]
        self.assertEqual(len(ev), 1, self.log_lines())
