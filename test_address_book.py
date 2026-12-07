#!/usr/bin/env python3
"""The address book (table `addresses`, `rookery addresses`).

    python3 -m unittest test_address_book -v

Tests use a temp ROOKERY_DB, HOME and ROOKERY_ROOT and never touch the real database.
"""
import json
import os
import subprocess
import sys
import time
import unittest

import address_book as AB
import rookery as R
import rookery_identity as RI
import turn_block as TB
from test_hooks import Base, CLI, HERE


class TestSeed(Base):
    def test_open_db_makes_the_table(self):
        have = {r[0] for r in self.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertIn("addresses", have)

    def test_seed_gives_bound_identities_a_row_with_up_agents_facts(self):
        sid = self.alpha["session_id"]
        RI.bind(self.conn, sid, self.me["agent_id"], "herdr-pane", "w1:p1")
        self.conn.execute("INSERT INTO up_agents(agent_id, session_id, harness, role, repo, task_id, "
                          "binding_kind, updated_at) VALUES(?,?,?,?,?,?,?,?)",
                          (self.me["agent_id"], sid, "kimi", "writer", "/r/x", "t-1", "herdr-pane", "now"))
        added = AB.seed(self.conn, host="razer")
        self.assertEqual(added, 1)            # researcher and swe hold no binding
        row = self.conn.execute("SELECT host, harness, cwd FROM addresses WHERE agent_id=?",
                                (self.me["agent_id"],)).fetchone()
        self.assertEqual(tuple(row), ("razer", "kimi", "/r/x"))
        self.assertEqual(AB.seed(self.conn, host="razer"), 0)      # idempotent

    def test_seed_skips_ended_sessions(self):
        beta = RI.new_session(self.conn, name="beta")
        b = RI.new_identity(self.conn, beta["session_id"], "b")
        RI.bind(self.conn, beta["session_id"], b["agent_id"], "herdr-pane", "w1:p2")
        RI.end_session(self.conn, "beta")
        AB.seed(self.conn, host="razer")
        self.assertIsNone(self.conn.execute("SELECT 1 FROM addresses WHERE agent_id=?",
                                            (b["agent_id"],)).fetchone())


class TestRegister(Base):
    def test_none_keeps_the_stored_value(self):
        sid, aid = self.alpha["session_id"], self.me["agent_id"]
        AB.register(self.conn, sid, aid, "razer", harness="claude", cwd="/a", contract="/c.md")
        AB.register(self.conn, sid, aid, "razer", harness=None, cwd="/b", contract=None)
        row = self.conn.execute("SELECT harness, cwd, contract FROM addresses WHERE agent_id=?",
                                (aid,)).fetchone()
        self.assertEqual(tuple(row), ("claude", "/b", "/c.md"))

    def test_harness_from_env(self):
        self.assertEqual(AB.harness_from_env({"ROOKERY_HARNESS": "kimi", "CLAUDE_PROJECT_DIR": "/x"}), "kimi")
        self.assertEqual(AB.harness_from_env({"CLAUDE_PROJECT_DIR": "/x"}), "claude")
        self.assertIsNone(AB.harness_from_env({}))

    def test_host_name_override(self):
        old = os.environ.get("ROOKERY_HOST")
        os.environ["ROOKERY_HOST"] = "razer"
        try:
            self.assertEqual(AB.host_name(), "razer")
        finally:
            if old is None:
                os.environ.pop("ROOKERY_HOST")
            else:
                os.environ["ROOKERY_HOST"] = old


class TestHooks(Base):
    def test_session_start_registers_the_agent(self):
        env = self.env(ROOKERY_HOST="razer", CLAUDE_PROJECT_DIR=HERE, ROOKERY_CONTRACT="/k/c.md")
        self.hook("session-start", {"session_id": "cs-1", "source": "startup"}, env=env)
        e = AB.lookup(self.conn, agent_id=self.me["agent_id"])[0]
        self.assertEqual((e["host"], e["harness"], e["cwd"], e["contract"]),
                         ("razer", "claude", HERE, "/k/c.md"))
        self.assertIsNotNone(e["last_seen"])
        self.assertIn({"kind": "claude-session", "value": "cs-1"}, e["transports"])

    def test_prompt_and_stop_move_last_seen(self):
        self.hook("session-start", {"source": "startup"})
        self.conn.execute("UPDATE nodes SET last_seen=1 WHERE node_id=?", (self.me["agent_id"],))
        self.conn.commit()
        self.hook("prompt", {"prompt": "hi"})
        seen = self.conn.execute("SELECT last_seen FROM nodes WHERE node_id=?",
                                 (self.me["agent_id"],)).fetchone()[0]
        self.assertGreater(seen, 1)
        self.conn.execute("UPDATE nodes SET last_seen=1 WHERE node_id=?", (self.me["agent_id"],))
        self.conn.commit()
        self.hook("stop", {"last_assistant_message": "done"})
        seen = self.conn.execute("SELECT last_seen FROM nodes WHERE node_id=?",
                                 (self.me["agent_id"],)).fetchone()[0]
        self.assertGreater(seen, 1)


class TestLookupAndCli(Base):
    def test_transports_keep_binding_order_and_cli_lists_them(self):
        sid, aid = self.alpha["session_id"], self.me["agent_id"]
        RI.bind(self.conn, sid, aid, "herdr-pane", "w1:p1")
        RI.bind(self.conn, sid, aid, "tmux-pane", "%3")
        AB.register(self.conn, sid, aid, "razer", harness="claude", cwd="/a")
        self.conn.commit()
        e = AB.lookup(self.conn, agent_id=aid)[0]
        self.assertEqual([t["kind"] for t in e["transports"]], ["herdr-pane", "tmux-pane"])
        out = subprocess.run([sys.executable, CLI, "addresses", "--session", "alpha", "--json"],
                             capture_output=True, text=True, env=self.env(), cwd=HERE, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        rows = {r["name"]: r for r in json.loads(out.stdout)}
        self.assertEqual(rows["me"]["host"], "razer")
        self.assertEqual(rows["me"]["last_seen"], "never")
        self.assertEqual(set(rows), {"me", "researcher", "swe"})

    def test_unknown_session_fails(self):
        out = subprocess.run([sys.executable, CLI, "addresses", "--session", "nope"],
                             capture_output=True, text=True, env=self.env(), cwd=HERE, timeout=30)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn('No session "nope"', out.stderr + out.stdout)


class TestUpRegisters(Base):
    """`rookery up` writes the address row itself: a hookless agent never fires the session-start
    hook, so the book must learn host, harness and cwd from up (the ladder reads them for tier 3)."""

    def test_up_registers_hookless_agents(self):
        repo = os.path.join(self.tmp.name, "repo")
        os.makedirs(repo)
        subprocess.run(["git", "init", "-q", repo], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        team = {"session": "beta", "task": "t", "agents": [
            {"name": "writer", "harness": "kimi", "role": "writer", "task_id": "T1", "repo": repo},
            {"name": "reader", "harness": "claude", "role": "reader"}]}
        tf = os.path.join(self.tmp.name, "team.json")
        with open(tf, "w") as fh:
            json.dump(team, fh)
        out = subprocess.run([sys.executable, CLI, "up", tf, "--no-launch"],
                             capture_output=True, text=True, cwd=repo,
                             env=self.env(session=False, node=False), timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        rows = {e["name"]: e for e in AB.lookup(self.conn) if e["session"] == "beta"}
        self.assertEqual(set(rows), {"writer", "reader"})
        self.assertEqual(rows["writer"]["harness"], "kimi")     # up_agents wins, as claimed
        self.assertTrue(rows["writer"]["host"])
        self.assertIn("beta", rows["writer"]["cwd"])            # the writer's worktree path
        self.assertIn("writer", rows["writer"]["cwd"])
        self.assertEqual(rows["reader"]["harness"], "claude")
        self.assertTrue(rows["reader"]["cwd"].endswith(os.path.join("agents", "beta", "reader")))


    def test_build_rows_creates_no_workspace_dirs(self):
        """_build_rows is one DB transaction: it must not create folders on disk. A rolled-back
        up must leave no orphaned agent workspace behind."""
        import cli_workspace
        team = {"session": "gamma", "task": "t",
                "agents": [{"name": "reader", "harness": "claude", "role": "reader"}]}
        cli_workspace._build_rows(self.conn, team, self.tmp.name, self.root, {})
        e = [x for x in AB.lookup(self.conn) if x["session"] == "gamma"][0]
        self.assertTrue(e["cwd"].endswith(os.path.join("agents", "gamma", "reader")))
        self.assertFalse(os.path.exists(os.path.join(self.root, "agents", "gamma")),
                         "the up transaction must not create workspace folders")


if __name__ == "__main__":
    unittest.main()
