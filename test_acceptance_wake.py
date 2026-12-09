#!/usr/bin/env python3
"""Acceptance 5-7 of the herdr-branch / Rookery call-back PRD, against real transports.

    ROOKERY_ACCEPT=1 python3 -m unittest test_acceptance_wake -v

One real watcher (`rookery_cli.py watch`) runs as a subprocess on a scratch database, with a
temp HOME that holds the test config. The agents are stand-ins from fixtures/bin.

  h-agent: a live herdr pane (boxagent). A5, tier 1.
  t-agent: a live tmux pane on a private tmux server. A5, tier 2.

  p-agent: no pane at all, harness claude. A5, tier 3 (inboxagent reads the mail).
  g-agent: dead herdr and tmux panes, harness kimi. A6 and A7: tiers 1 and 2 fail, tier 4 runs.
  f-agent: a dead herdr pane, then a live tmux pane. A7: tier 1 fails, tier 2 delivers.

No model runs: tier 3 starts inboxagent, and tier 4 writes to a file. For an agent with panes,
tiers 3 and 4 wait `after_s` (5 minutes by default). Here the wait is 5 s, so the test ends in
about 70 s. The test needs HERDR_ENV=1, herdr and tmux. It opens one herdr tab and closes it at
the end.
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
FIXBIN = os.path.join(HERE, "fixtures", "bin")
CLI = os.path.join(HERE, "rookery_cli.py")
DEADLINE_S = 60                     # PRD acceptance 5: razer wakes within 60 s
WAIT_ALL_S = 150


def _ready():
    if os.environ.get("ROOKERY_ACCEPT") != "1":
        return "set ROOKERY_ACCEPT=1 to run the acceptance test"
    if os.environ.get("HERDR_ENV") != "1" or not shutil.which("herdr"):
        return "needs a herdr session (HERDR_ENV=1)"
    if not shutil.which("tmux"):
        return "needs tmux"
    return None


def _lines(path):
    if not os.path.exists(path):
        return []
    with open(path) as fh:
        return [json.loads(x) for x in fh if x.strip()]


@unittest.skipIf(_ready(), _ready() or "")
class Acceptance(unittest.TestCase):
    def setUp(self):
        self._saved = dict(os.environ)
        self.tmp = tempfile.TemporaryDirectory(prefix="rookery-accept-")
        t = self.tmp.name
        self.root = os.path.join(t, "root")
        self.work = os.path.join(t, "work")
        os.makedirs(self.root)
        os.makedirs(self.work)
        for k in list(os.environ):
            if k.startswith("ROOKERY_") or k in ("TMUX", "TMUX_PANE", "HERDR_PANE_ID"):
                os.environ.pop(k)
        os.environ.update(HOME=t, ROOKERY_DB=os.path.join(t, "t.db"), ROOKERY_ROOT=self.root,
                          TMUX_TMPDIR=t, INBOXAGENT_LOG=os.path.join(t, "inbox.log"))
        self.human_log = os.path.join(t, "human.log")
        self.herdr_tab = None
        self.watcher = None

        import rookery_identity as RI
        import turn_block as TB
        import address_book as AB
        self.RI, self.TB = RI, TB
        cfg = RI.load_config(persist=False)
        cfg["last_resort"] = {
            "after_s": 5,
            "headless": {"enabled": True, "min_free_mb": 0, "max_per_hour": 10,
                         "argv": {"claude": [os.path.join(FIXBIN, "inboxagent"), "{text}"]}},
            "human": [["sh", "-c", 'printf "%s\\n" "$0" >> ' + self.human_log, "{text}"]],
        }
        os.makedirs(os.path.join(t, ".rookery"))
        with open(os.path.join(t, ".rookery", "config.json"), "w") as fh:
            json.dump(cfg, fh)

        self.conn = TB.open_db()
        self.sid = RI.new_session(self.conn, name="accept")["session_id"]
        self.me = RI.new_identity(self.conn, self.sid, "tester")
        self.ids = {n: RI.new_identity(self.conn, self.sid, n)
                    for n in ("h-agent", "t-agent", "p-agent", "g-agent", "f-agent")}
        for n in self.ids:
            self._idle(n)
        AB.register(self.conn, self.sid, self.ids["p-agent"]["agent_id"], AB.host_name(),
                    harness="claude", cwd=self.work)
        AB.register(self.conn, self.sid, self.ids["g-agent"]["agent_id"], AB.host_name(),
                    harness="kimi", cwd=self.work)
        self.conn.commit()

    def tearDown(self):
        if self.watcher and self.watcher.poll() is None:
            self.watcher.send_signal(signal.SIGTERM)
            try:
                self.watcher.wait(10)
            except subprocess.TimeoutExpired:
                self.watcher.kill()
        if self.herdr_tab:
            subprocess.run(["herdr", "tab", "close", self.herdr_tab], capture_output=True)
        subprocess.run(["tmux", "kill-server"], capture_output=True)   # the private server only
        self.conn.close()
        os.environ.clear()
        os.environ.update(self._saved)
        self.tmp.cleanup()

    # helpers
    def _idle(self, name):
        ws = self.TB.workspace(self.root, "accept", name)
        os.makedirs(os.path.join(ws, "state"), exist_ok=True)
        self.TB.write_json_atomic(os.path.join(ws, "state", "turn.json"),
                                  {"state": "idle", "since": time.time()})

    def _bind(self, name, kind, value):
        self.RI.bind(self.conn, self.sid, self.ids[name]["agent_id"], kind, value)
        self.conn.commit()

    def _box_cmd(self, log):
        return f"{sys.executable} {os.path.join(FIXBIN, 'boxagent')} {log}"

    def _tmux_box(self, log):
        r = subprocess.run(["tmux", "new-session", "-d", "-P", "-F", "#{pane_id}", "-x", "200",
                            "-y", "50", self._box_cmd(log)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def _herdr_box(self, log):
        r = subprocess.run(["herdr", "tab", "create", "--cwd", self.work, "--label",
                            "rookery-accept", "--no-focus"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        res = json.loads(r.stdout)["result"]
        pane, self.herdr_tab = res["root_pane"]["pane_id"], res["tab"]["tab_id"]
        # one send: a shell that still loads keeps the typed line and runs it when ready.
        # A second send would land in boxagent's input box.
        subprocess.run(["herdr", "pane", "run", pane, self._box_cmd(log)], capture_output=True)
        deadline = time.time() + 45
        while time.time() < deadline:
            time.sleep(1)
            screen = subprocess.run(["herdr", "pane", "read", pane, "--source", "visible"],
                                    capture_output=True, text=True).stdout
            if "❯" in screen:
                return pane
        self.fail(f"boxagent did not start in herdr pane {pane}")

    def _deliveries(self, name):
        aid = self.ids[name]["agent_id"]
        return [(d["tier"], d["result"]) for d in
                _lines(os.path.join(self.root, "postmaster", "deliveries.jsonl"))
                if d.get("agent_id") == aid]

    # the test
    def test_acceptance_5_6_7(self):
        t = self.tmp.name
        logs = {n: os.path.join(t, n + ".box") for n in ("h-agent", "t-agent", "f-agent")}
        self._bind("h-agent", "herdr-pane", self._herdr_box(logs["h-agent"]))
        self._bind("t-agent", "tmux-pane", self._tmux_box(logs["t-agent"]))
        self._bind("g-agent", "herdr-pane", "w99:gone1")
        self._bind("g-agent", "tmux-pane", "%999")
        self._bind("f-agent", "herdr-pane", "w99:gone2")
        self._bind("f-agent", "tmux-pane", self._tmux_box(logs["f-agent"]))

        # the same herdr setting as systemd/rookery-watch.service: a service has no HERDR_ENV
        env = {k: v for k, v in os.environ.items() if k not in ("HERDR_ENV", "HERDR_PANE_ID")}
        env.update(PYTHONUNBUFFERED="1", ROOKERY_HERDR="force")
        self.watcher = subprocess.Popen([sys.executable, CLI, "watch", "--root", self.root],
                                        env=env, stdout=subprocess.DEVNULL,
                                        stderr=open(os.path.join(t, "watch.err"), "w"))
        time.sleep(3)                          # the first sweep finds no mail
        import rookery as R
        sent = time.time()
        for n, ident in self.ids.items():
            R.send(self.conn, self.me["agent_id"], ident["agent_id"], f"accept {n}",
                   topic=f"A-{n}", session_id=self.sid)
        self.conn.commit()

        def done():
            return (all(_lines(p) for p in logs.values()) and _lines(os.environ["INBOXAGENT_LOG"])
                    and os.path.exists(self.human_log))
        deadline = sent + WAIT_ALL_S
        while time.time() < deadline and not done():
            time.sleep(1)
        self.assertIsNone(self.watcher.poll(), "the watcher exited")

        head = _lines(os.environ["INBOXAGENT_LOG"])
        took = {n: round(_lines(logs[n])[0]["at"] - sent, 1) for n in logs if _lines(logs[n])}
        if head:
            took["p-agent"] = round(head[0]["at"] - sent, 1)
        print(f"\nseconds from send to wake: {took}")
        # A5: each tier wakes its agent within 60 s, once
        for n in ("h-agent", "t-agent"):
            got = _lines(logs[n])
            self.assertEqual(len(got), 1, f"{n}: {got}")
            self.assertIn(f"new mail for {n}", got[0]["line"])
            self.assertLess(got[0]["at"] - sent, DEADLINE_S, n)
        self.assertEqual(self._deliveries("h-agent"), [(1, "pushed")])
        self.assertEqual(self._deliveries("t-agent"), [(2, "pushed")])
        self.assertEqual(len(head), 1, head)
        self.assertLess(head[0]["at"] - sent, DEADLINE_S, "p-agent")
        self.assertEqual(head[0]["env"].get("ROOKERY_NODE"), "p-agent")
        self.assertEqual(os.path.realpath(head[0]["cwd"]), os.path.realpath(self.work))
        self.assertEqual(head[0]["rc"], 0, head[0]["inbox"])
        self.assertIn("A-p-agent", head[0]["inbox"])           # the session read its own mail
        self.assertEqual(self._deliveries("p-agent"), [(3, "pushed")])

        # A6 + A7: herdr and tmux both dead; the ladder falls to tier 4 by itself, and the
        # delivery log names each tier tried
        with open(self.human_log) as fh:
            human = fh.read()
        self.assertIn("g-agent", human)
        self.assertNotIn("p-agent", human)
        g = self._deliveries("g-agent")
        self.assertIn((1, "failed"), g)
        self.assertIn((2, "failed"), g)
        self.assertEqual(g[-2:], [(3, "skipped"), (4, "pushed")])

        # A7: tier 1 fails, tier 2 delivers
        self.assertEqual(len(_lines(logs["f-agent"])), 1)
        self.assertEqual(self._deliveries("f-agent"), [(1, "failed"), (2, "pushed")])


if __name__ == "__main__":
    unittest.main()
