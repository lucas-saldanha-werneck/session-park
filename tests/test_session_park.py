import json, os, signal, subprocess, sys, tempfile, threading, time, unittest, urllib.request, urllib.error

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib"))
import session_park as sp  # noqa: E402

SID = "11111111-2222-3333-4444-555555555555"
SID2 = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def cp(out="", code=0, err=""):
    return subprocess.CompletedProcess([], code, out, err)


class FakeMac:
    """Pretends to be a Mac with one Claude (pid 200) in tmux session "t1", pane pid 100, shown in iTerm tty ttys005."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.alive_pids = {100, 150, 200, 201}
        sp.ITERM["down_until"] = 0.0
        self.sessions = {"t1"}
        self.windows = {"7": {"tty": "/dev/ttys005", "bounds": [10, 20, 600, 500]}}
        self.calls = []
        self.t = 1000.0
        self.on_open = None

    def osa(self, script, timeout=20):
        self.calls.append(("osa", script))
        if "close s" in script:
            for wid, w in list(self.windows.items()):
                if w["tty"] in script:
                    del self.windows[wid]
                    return cp("closed")
            return cp("none")
        if "create window" in script:
            self.windows["9"] = {"tty": "/dev/ttys009", "bounds": [10, 20, 600, 500]}
            if self.on_open:
                self.on_open()
            return cp("9|/dev/ttys009")
        if "get bounds of (first window whose id is" in script:
            wid = script.split("id is ")[1].split(")")[0]
            b = self.windows.get(wid, {}).get("bounds")
            return cp(", ".join(map(str, b)) if b else "", 0 if b else 1)
        if "tty of s is" in script:
            for wid, w in self.windows.items():
                if w["tty"] in script:
                    b = w["bounds"]
                    return cp(f"{wid}|{b[0]},{b[1]},{b[2]},{b[3]}|1|1")
            return cp("")
        return cp("")

    def tty_procs(self, tty):
        return getattr(self, "tty_commands", {}).get(tty, ["zsh"])

    def tmux(self, *args):
        self.calls.append(("tmux",) + args)
        if args[0] == "new-session":
            self.sessions.add(args[3])
            if self.on_open:
                self.on_open()
            return cp()
        if args[0] == "list-sessions":
            return cp("\n".join(sorted(self.sessions)))
        if args[0] == "list-panes":
            return cp("100|/tmp\n") if args[3] == "=t1" and "t1" in self.sessions else cp("")
        if args[0] == "list-clients":
            return cp("/dev/ttys005\n") if "t1" in self.sessions else cp("")
        if args[0] == "kill-session":
            self.sessions.discard(args[2].lstrip("="))
            self.alive_pids -= {100, 150, 201}
            return cp()
        return cp()

    def alive(self, pid):
        return pid in self.alive_pids

    def open_writes(self, pids):
        return {k: v & set(pids) for k, v in getattr(self, "writes", {}).items() if v & set(pids)}

    def procs(self):
        return {100: (1, 1024, "zsh"), 150: (100, 2048, "node launcher"), 200: (150, 400 * 1024, "claude"),
                201: (200, 10 * 1024, "mcp")}

    def kill(self, pid, sig):
        self.calls.append(("kill", pid, sig))
        if sig in (signal.SIGTERM, signal.SIGKILL):
            self.alive_pids.discard(pid)

    def sleep(self, s):
        self.t += s

    def now(self):
        return self.t

    def footprint_mb(self, pids):
        return None  # falls back to rss

    def front_app(self):
        return "com.example.editor"

    def activate(self, bundle_id):
        self.calls.append(("activate", bundle_id))

    def iterm_running(self):
        return True

    def launch_iterm(self):
        pass


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        cfgfile = os.path.join(self.tmp, "config.json")
        with open(cfgfile, "w") as f:
            json.dump({"claude_dir": os.path.join(self.tmp, "claude"), "state_dir": os.path.join(self.tmp, "state"),
                       "allowed_hosts": ["sessions.example.com"], "access_emails": ["me@example.com"],
                       "port": 0, "load_log": os.path.join(self.tmp, "no-log.jsonl"),
                       "hide_cwd": []}, f)
        self.cfg = sp.load_config(cfgfile)
        os.makedirs(os.path.join(self.cfg["claude_dir"], "sessions"))
        self.write_session(200, SID, "idle", "t1:@1.%1")
        self.mac = FakeMac(self.cfg)
        sp.BG_CACHE.update(key=None)

    def write_session(self, pid, sid, status, tmux, kind="interactive", name="Proj", cwd=None):
        with open(os.path.join(self.cfg["claude_dir"], "sessions", f"{pid}.json"), "w") as f:
            json.dump({"pid": pid, "sessionId": sid, "cwd": cwd or self.tmp, "kind": kind, "tmux": tmux, "name": name,
                       "status": status, "updatedAt": 1700000000000, "bridgeSessionId": "session_x"}, f)


class TestList(Base):
    def test_lists_tmux_interactive_only(self):
        self.write_session(300, SID2, "idle", "", name="no tmux")      # not in tmux
        self.write_session(301, SID2, "idle", "t1:@1.%1", kind="bg")    # background session
        got = sp.open_sessions(self.cfg, self.mac)
        self.assertEqual([s["id"] for s in got], [SID])
        self.assertTrue(got[0]["rc"])
        self.assertFalse(got[0]["protected"])

    def test_dead_pid_or_missing_tmux_is_skipped(self):
        self.mac.sessions = set()
        self.assertEqual(sp.open_sessions(self.cfg, self.mac), [])

    def test_protect_by_name_or_id_prefix(self):
        self.cfg["protect"] = ["Proj"]
        self.assertTrue(sp.open_sessions(self.cfg, self.mac)[0]["protected"])
        self.cfg["protect"] = [SID[:8]]
        self.assertTrue(sp.open_sessions(self.cfg, self.mac)[0]["protected"])


class TestHide(Base):
    PATS = ["/tmp", "/private/tmp", "scratchpad", "_wip", "_linux-test", "x-*"]

    def test_patterns(self):
        h = lambda c: sp.cwd_hidden(c, self.PATS)  # noqa: E731
        self.assertTrue(h("/tmp"))
        self.assertTrue(h("/private/tmp/claude-1/s/a/scratchpad/t"))
        self.assertTrue(h("/home/me/Tools/_wip/idea-1"))
        self.assertTrue(h("/home/me/_linux-test"))
        self.assertTrue(h("/home/me/x-demo/app"))
        self.assertFalse(h("/tmpfoo/app"))              # a "/" pattern is a folder, not a text prefix
        self.assertFalse(h("/home/me/wip/app"))         # a name must match a whole path segment
        self.assertFalse(h("/home/me/Projects/app"))
        self.assertFalse(h(""))
        self.assertFalse(sp.cwd_hidden("/tmp/a", []))

    def make_sub(self, sid):
        d = os.path.join(self.cfg["claude_dir"], "projects", "-p")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, sid + ".jsonl"), "w") as f:
            f.write(json.dumps({"type": "custom-title", "customTitle": "x · sub-a", "sessionId": sid}) + "\n")
            f.write(json.dumps({"type": "repl-mode", "replMode": True, "sessionId": sid}) + "\n")

    def test_state_hides_and_counts(self):
        self.cfg["hide_cwd"] = self.PATS
        self.write_session(200, SID, "idle", "t1:@1.%1", cwd="/home/me/open-app")   # the temp dir may itself be /tmp
        sp.REPL_CACHE.clear()
        self.make_sub(SID2)
        sp.save_closed(self.cfg, [{"id": SID2, "name": "sub-a", "cwd": "/home/me/app", "closed_at": 1},
                                  {"id": "c" * 8 + SID[8:], "name": "t", "cwd": "/private/tmp/x", "closed_at": 2},
                                  {"id": "d" * 8 + SID[8:], "name": "keep", "cwd": "/home/me/app", "closed_at": 3}])
        st = sp.state(self.cfg, self.mac, show_hidden=False)
        self.assertEqual([c["name"] for c in st["closed"]], ["keep"])
        self.assertEqual(st["hidden"]["closed"], 2)
        self.assertEqual(st["hidden"]["total"], 2)
        self.assertEqual([o["id"] for o in st["open"]], [SID])      # a normal open session stays
        full = sp.state(self.cfg, self.mac, show_hidden=True)
        self.assertEqual({c["name"]: c.get("hide") for c in full["closed"]},
                         {"sub-a": "subsession", "t": "test folder", "keep": None})
        self.cfg["hide_subsessions"] = False
        sp.REPL_CACHE.clear()
        self.assertEqual(len(sp.state(self.cfg, self.mac, show_hidden=False)["closed"]), 2)

    def test_open_test_folder_hidden(self):
        self.cfg["hide_cwd"] = self.PATS
        self.write_session(200, SID, "idle", "t1:@1.%1", cwd="/private/tmp/claude-501/s/1/scratchpad/conversas")
        st = sp.state(self.cfg, self.mac, show_hidden=False)
        self.assertEqual((st["open"], st["hidden"]["open"], st["hidden"]["total"]), ([], 1, 1))

    def test_hide_first_prompts(self):
        PID3 = "d" * 8 + SID[8:]
        d = os.path.join(self.cfg["claude_dir"], "projects", "-p")
        os.makedirs(d, exist_ok=True)
        cmd = "<command-message>x:run</command-message>\n<command-name>/x:run</command-name>"
        with open(os.path.join(d, SID2 + ".jsonl"), "w") as f:
            f.write(json.dumps({"type": "user", "message": {"role": "user", "content": cmd}}) + "\n")
        with open(os.path.join(d, PID3 + ".jsonl"), "w") as f:
            f.write(json.dumps({"type": "user", "message": {"role": "user", "content": "hello"}}) + "\n")
        sp.OPENER_CACHE.clear()
        sp.save_closed(self.cfg, [{"id": SID2, "name": "robot", "cwd": "/home/me/app", "closed_at": 1},
                                  {"id": PID3, "name": "person", "cwd": "/home/me/app", "closed_at": 2}])
        self.cfg["hide_first_prompts"] = []
        self.assertEqual(len(sp.state(self.cfg, self.mac, show_hidden=False)["closed"]), 2)
        self.cfg["hide_first_prompts"] = ["/x:run"]
        st = sp.state(self.cfg, self.mac, show_hidden=False)
        self.assertEqual([c["name"] for c in st["closed"]], ["person"])
        full = sp.state(self.cfg, self.mac, show_hidden=True)
        self.assertEqual({c["name"]: c.get("hide") for c in full["closed"]}, {"robot": "robot", "person": None})
        self.assertEqual(sp.robot_reason({"opener": "/x:run now"}, self.cfg), "robot")
        self.assertEqual(sp.robot_reason({"opener": "hello", "prompts": 1}, self.cfg), "")



class TestEndedOutside(Base):
    def ids(self, st):
        return [c["id"] for c in st["closed"]]

    def test_killed_session_joins_closed_once(self):
        self.assertEqual(self.ids(sp.state(self.cfg, self.mac)), [])
        self.mac.alive_pids -= {100, 150, 200, 201}   # killed from a shell, tmux session gone
        self.mac.sessions = set()
        st = sp.state(self.cfg, self.mac)
        self.assertEqual(self.ids(st), [SID])
        self.assertEqual(st["closed"][0]["ended"], "outside")
        self.assertEqual(self.ids(sp.state(self.cfg, self.mac)), [SID])  # no duplicate on the next look

    def test_clear_in_same_process_is_not_closed(self):
        sp.state(self.cfg, self.mac)
        self.write_session(200, SID2, "idle", "t1:@1.%1")   # /clear: same pid, new id
        st = sp.state(self.cfg, self.mac)
        self.assertEqual(self.ids(st), [])
        self.assertEqual([s["id"] for s in st["open"]], [SID2])

    def test_closed_here_is_not_added_again(self):
        sp.state(self.cfg, self.mac)
        sp.close_session(self.cfg, self.mac, SID)
        closed = sp.state(self.cfg, self.mac)["closed"]
        self.assertEqual([c["id"] for c in closed], [SID])
        self.assertIsNone(closed[0].get("ended"))


class TestClose(Base):
    def test_close_saves_state_then_stops_only_that_session(self):
        res = sp.close_session(self.cfg, self.mac, SID)
        self.assertEqual(res["bounds"], [10, 20, 600, 500])
        self.assertEqual(res["ram_mb"], 413)
        self.assertEqual(res["left_processes"], 0)
        self.assertFalse(res["tmux_left"])
        self.assertNotIn("7", self.mac.windows)
        closed = sp.load_closed(self.cfg)
        self.assertEqual(closed[0]["id"], SID)
        self.assertEqual(closed[0]["bounds"], [10, 20, 600, 500])
        tmux_cmds = [c[1] for c in self.mac.calls if c[0] == "tmux"]
        self.assertNotIn("kill-server", tmux_cmds)
        self.assertIn(("tmux", "kill-session", "-t", "=t1"), self.mac.calls)
        self.assertIn(("kill", 200, signal.SIGTERM), self.mac.calls)

    def test_busy_is_refused_and_nothing_stopped(self):
        self.write_session(200, SID, "busy", "t1:@1.%1")
        with self.assertRaises(sp.Refused) as e:
            sp.close_session(self.cfg, self.mac, SID)
        self.assertEqual(str(e.exception), "busy")
        self.assertFalse([c for c in self.mac.calls if c[0] in ("kill",) or c[:2] == ("tmux", "kill-session")])
        self.assertEqual(sp.load_closed(self.cfg), [])

    def test_iterm_not_answering_still_closes_through_tmux(self):
        real = self.mac.osa
        self.mac.osa = lambda script, timeout=20: cp("", 1, "AppleEvent timed out (-1712)") if "tty of s is" in script or "close s" in script else real(script)
        res = sp.close_session(self.cfg, self.mac, SID)
        self.assertFalse(res["tmux_left"])
        self.assertEqual(res["left_processes"], 0)
        self.assertEqual(res["tab_pending"], ["/dev/ttys005"])
        self.assertEqual(sp.load_closed(self.cfg)[0]["id"], SID)
        self.assertEqual([t["tty"] for t in sp.load_tabs(self.cfg)], ["/dev/ttys005"])   # kept for the sweep
        log = open(os.path.join(self.cfg["state_dir"], "session-park.log")).read()
        self.assertIn("iTerm did not answer; closing through tmux", log)
        self.assertIn("not closed (iTerm not answering)", log)

    def test_protected_is_refused(self):
        self.cfg["protect"] = ["Proj"]
        with self.assertRaises(sp.Refused):
            sp.close_session(self.cfg, self.mac, SID)

    def test_unknown_is_refused(self):
        with self.assertRaises(sp.Refused):
            sp.close_session(self.cfg, self.mac, SID2)


class TestReopen(Base):
    def test_reopen_at_saved_bounds_and_moves_back(self):
        sp.close_session(self.cfg, self.mac, SID)

        def started():  # the new window starts Claude again with the same conversation
            self.mac.alive_pids |= {200}
            self.mac.sessions.add("t2")
            self.write_session(200, SID, "idle", "t2:@1.%1")
        self.mac.on_open = started
        res = sp.reopen_session(self.cfg, self.mac, SID, wait_s=5)
        self.assertEqual(res["bounds_saved"], [10, 20, 600, 500])
        self.assertEqual(res["bounds_now"], [10, 20, 600, 500])
        self.assertTrue(res["rc"])
        self.assertEqual(sp.load_closed(self.cfg), [])
        script = [c[1] for c in self.mac.calls if c[0] == "osa" and "create window" in c[1]][0]
        self.assertIn("set bounds of w to {10, 20, 600, 500}", script)
        self.assertIn("--resume " + SID, script)
        self.assertIn("--remote-control", script)
        self.assertIn(("activate", "com.example.editor"), self.mac.calls)  # focus given back

    def test_reopen_that_does_not_start_stays_closed(self):
        sp.close_session(self.cfg, self.mac, SID)
        with self.assertRaises(sp.Refused) as e:
            sp.reopen_session(self.cfg, self.mac, SID, wait_s=2)
        self.assertEqual(str(e.exception), "did_not_start")
        self.assertEqual(len(sp.load_closed(self.cfg)), 1)
        self.assertNotIn("9", self.mac.windows)  # the window it opened was closed again

    def test_reopen_cmd_quotes(self):
        cmd = sp.reopen_cmd(self.cfg, {"id": SID, "cwd": "/a b/c'd", "name": "x; rm -rf /"})
        self.assertIn("cd '/a b/c'\"'\"'d'", cmd)
        self.assertIn("'x; rm -rf /'", cmd)

    def test_applescript_string_escape(self):
        self.assertEqual(sp.as_str('a"b\\c'), '"a\\"b\\\\c"')


class TestNoIterm(Base):
    def down(self):
        real = self.mac.osa
        self.mac.osa = lambda script, timeout=20: cp("", 1, "AppleEvent timed out (-1712)") if "iTerm" in script else real(script, timeout)

    def test_reopen_without_iterm_starts_a_detached_tmux(self):
        sp.close_session(self.cfg, self.mac, SID)
        self.down()
        def started():
            self.write_session(300, SID, "idle", "claude-retry-sp-x:@1.%1")
            self.mac.alive_pids.add(300)
            self.mac.sessions.add("claude-retry-sp-x")
        self.mac.on_open = started
        res = sp.reopen_session(self.cfg, self.mac, SID, wait_s=5)
        self.assertIsNone(res["window"])
        self.assertTrue(res["detached"].startswith("claude-retry-sp-"))
        new = [c for c in self.mac.calls if c[:2] == ("tmux", "new-session")][0]
        self.assertIn("--remote-control", new[-1])
        self.assertFalse([c for c in self.mac.calls if c[0] == "osa" and "create window" in c[1]])
        self.assertEqual(sp.load_closed(self.cfg), [])
        self.assertIn("without a window", open(os.path.join(self.cfg["state_dir"], "session-park.log")).read())

    def test_reopen_detached_that_does_not_start_is_undone(self):
        sp.close_session(self.cfg, self.mac, SID)
        self.mac.sessions = set()
        self.mac.on_open = None
        self.down()
        with self.assertRaises(sp.Refused):
            sp.reopen_session(self.cfg, self.mac, SID, wait_s=3)
        self.assertEqual(self.mac.sessions, set())
        self.assertEqual(sp.load_closed(self.cfg)[0]["id"], SID)


class TestSweep(Base):
    def setUp(self):
        super().setUp()
        self.mac.sessions = {"claude-retry-1-1", "claude-retry-2-2", "mine"}
        self.mac.procs = lambda: {10: (1, 1, "zsh -c claude"), 11: (10, 1, "node launcher"), 12: (11, 1, "claude --x"),
                                  20: (1, 1, "zsh")}
        real = self.mac.tmux
        def tmux(*a):
            if a[0] == "list-panes" and a[1] == "-a":
                return cp("claude-retry-1-1|10\nclaude-retry-2-2|20\nmine|20\n")
            if a[0] == "list-clients" and a[1] == "-a":
                return cp("/dev/ttys050|claude-retry-2-2\n/dev/ttys051|mine\n")
            return real(*a)
        self.mac.tmux = tmux
        self.mac.alive_pids = {10, 11, 12, 20}
        os.unlink(os.path.join(self.cfg["claude_dir"], "sessions", "200.json"))

    def log(self):
        return open(os.path.join(self.cfg["state_dir"], "session-park.log")).read()

    def test_kills_only_empty_retry_sessions_after_a_grace(self):
        seen = {}
        sp.sweep(self.cfg, self.mac, seen)
        self.assertEqual(self.mac.sessions, {"claude-retry-1-1", "claude-retry-2-2", "mine"})   # first sight: wait
        self.mac.t += sp.SWEEP_EMPTY_S + 1
        sp.sweep(self.cfg, self.mac, seen)
        # 1-1 has Claude as a grandchild of the pane; "mine" is not a claude-retry name; only 2-2 goes
        self.assertEqual(self.mac.sessions, {"claude-retry-1-1", "mine"})
        self.assertIn("sweep: tmux claude-retry-2-2 had no Claude", self.log())

    def test_a_session_file_with_a_live_pid_keeps_it(self):
        self.write_session(20, SID, "idle", "claude-retry-2-2:@1.%1")
        seen = {}
        sp.sweep(self.cfg, self.mac, seen)
        self.mac.t += 500
        sp.sweep(self.cfg, self.mac, seen)
        self.assertIn("claude-retry-2-2", self.mac.sessions)

    def test_closes_tab_of_a_gone_tmux_but_not_a_busy_one(self):
        sp.note_tab(self.cfg, self.mac, "/dev/ttys060", "claude-retry-gone")
        sp.note_tab(self.cfg, self.mac, "/dev/ttys061", "claude-retry-gone2")
        self.mac.windows["8"] = {"tty": "/dev/ttys060", "bounds": [0, 0, 1, 1]}
        self.mac.tty_commands = {"/dev/ttys061": ["zsh", "vim"]}
        sp.sweep(self.cfg, self.mac, {})
        ttys = [t["tty"] for t in sp.load_tabs(self.cfg)]
        self.assertNotIn("8", self.mac.windows)
        self.assertNotIn("/dev/ttys060", ttys)
        self.assertIn("/dev/ttys061", ttys)    # vim runs there: left alone
        self.assertIn("/dev/ttys050", ttys)    # its tmux 2-2 still exists
        self.assertNotIn("/dev/ttys051", ttys)  # not a claude-retry tmux
        self.assertIn("iTerm tab /dev/ttys060 closed", self.log())

    def test_pending_tab_is_retried_when_iterm_answers_again(self):
        sp.note_tab(self.cfg, self.mac, "/dev/ttys060", "claude-retry-gone")
        real = self.mac.osa
        self.mac.osa = lambda script, timeout=20: cp("", 1, "timed out")
        sp.sweep(self.cfg, self.mac, {})
        self.assertIn("/dev/ttys060", [t["tty"] for t in sp.load_tabs(self.cfg)])
        self.mac.osa = real
        self.mac.t += sp.ITERM_DOWN_S + 1
        sp.sweep(self.cfg, self.mac, {})
        self.assertNotIn("/dev/ttys060", [t["tty"] for t in sp.load_tabs(self.cfg)])


class TestRun(unittest.TestCase):
    def test_bytes_that_are_not_utf8_do_not_raise(self):
        r = sp.run([sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'a\\xc3 b')"])
        self.assertEqual(r.returncode, 0)
        self.assertIn("a", r.stdout)


class TestRequestChecks(Base):
    def h(self, **kw):
        d = {"Host": "sessions.example.com", "Cf-Access-Authenticated-User-Email": "me@example.com"}
        d.update(kw)
        return {k.replace("_", "-"): v for k, v in d.items() if v is not None}

    def test_get_needs_known_host_and_access_mail(self):
        self.assertIsNone(sp.check_request(self.cfg, "GET", self.h(), "t"))
        self.assertEqual(sp.check_request(self.cfg, "GET", self.h(Host="evil.com"), "t"), "host")
        self.assertEqual(sp.check_request(self.cfg, "GET", {"Host": "sessions.example.com"}, "t"), "access")

    def test_post_needs_token_origin_and_json(self):
        ok = self.h(**{"X-CSRF-Token": "t", "Origin": "https://sessions.example.com", "Content-Type": "application/json"})
        self.assertIsNone(sp.check_request(self.cfg, "POST", ok, "t"))
        self.assertEqual(sp.check_request(self.cfg, "POST", dict(ok, **{"X-CSRF-Token": "x"}), "t"), "csrf")
        self.assertEqual(sp.check_request(self.cfg, "POST", dict(ok, Origin="https://evil.com"), "t"), "origin")
        self.assertEqual(sp.check_request(self.cfg, "POST", dict(ok, **{"Content-Type": "text/plain"}), "t"), "type")


class TestServer(Base):
    def test_http_roundtrip(self):
        import socket
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        self.cfg["port"] = port
        threading.Thread(target=sp.serve, args=(self.cfg, self.mac), daemon=True).start()
        base = f"http://127.0.0.1:{port}"
        for _ in range(50):
            try:
                urllib.request.urlopen(base + "/health", timeout=1)
                break
            except OSError:
                time.sleep(0.1)
        html = urllib.request.urlopen(base + "/").read().decode()
        self.assertNotIn("__SP_CONFIG__", html)
        tok = sp.token(self.cfg)
        self.assertIn(tok, html)
        st = json.load(urllib.request.urlopen(base + "/api/state"))
        self.assertEqual(st["open"][0]["id"], SID)
        req = urllib.request.Request(base + "/api/close", data=json.dumps({"id": SID}).encode(), method="POST",
                                     headers={"Content-Type": "application/json"})
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req)
        self.assertEqual(e.exception.code, 403)  # no CSRF token
        req.add_header("X-CSRF-Token", tok)
        self.assertEqual(urllib.request.urlopen(req).status, 202)
        for _ in range(50):
            st = json.load(urllib.request.urlopen(base + "/api/state"))
            if st["job"]["state"] != "running":
                break
            time.sleep(0.1)
        self.assertEqual(st["job"]["state"], "ok", st["job"])
        self.assertEqual(st["closed"][0]["id"], SID)
        self.assertEqual(st["open"], [])
        req = urllib.request.Request(base + "/api/settings", data=json.dumps({"suggest_idle_min": 30}).encode(),
                                     method="POST", headers={"Content-Type": "application/json"})
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req)
        self.assertEqual(e.exception.code, 403)  # no CSRF token
        req.add_header("X-CSRF-Token", tok)
        self.assertEqual(json.load(urllib.request.urlopen(req))["settings"], {"suggest_idle_min": 30, "bg_ignore": ["lavish-axi poll"]})
        self.assertEqual(json.load(urllib.request.urlopen(base + "/api/load?range=7d")), {"available": False})
        req = urllib.request.Request(base + "/api/rename", data=json.dumps({"id": SID, "name": "x"}).encode(),
                                     method="POST", headers={"Content-Type": "application/json"})
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req)
        self.assertEqual(e.exception.code, 403)  # no CSRF token


SCREEN = "  done\n" + "─" * 40 + "\n❯ {draft}\n" + "─" * 40 + "\n  status line\n"


class TestRename(Base):
    def setUp(self):
        super().setUp()
        self.draft = ""
        self.pane_info = "t1|100|0"
        real = self.mac.tmux

        def tmux(*args):
            if args[0] == "display-message":
                return cp(self.pane_info + "\n")
            if args[0] == "capture-pane":
                real(*args)
                return cp(SCREEN.format(draft=self.draft))
            if args[0] == "send-keys" and args[-1] == "Enter":
                self.write_session(200, SID, "idle", "t1:@1.%1", name=self.typed)
            if args[0] == "send-keys" and "-l" in args:
                self.typed = args[-1].split(" ", 1)[1]
            return real(*args)
        self.mac.tmux = tmux

    def test_open_idle_session_is_renamed_through_its_pane(self):
        res = sp.rename_session(self.cfg, self.mac, SID, "  New   name ")
        self.assertEqual(res, {"name": "New name", "confirmed": True})
        self.assertIn(("tmux", "send-keys", "-t", "%1", "-l", "--", "/rename New name"), self.mac.calls)
        self.assertIn(("tmux", "send-keys", "-t", "%1", "Enter"), self.mac.calls)

    def test_refused_when_busy_draft_or_no_prompt(self):
        self.draft = "half a message"
        with self.assertRaises(sp.Refused) as e:
            sp.rename_session(self.cfg, self.mac, SID, "X")
        self.assertEqual(str(e.exception), "draft")
        self.assertFalse(any(c[:2] == ("tmux", "send-keys") for c in self.mac.calls))
        self.assertRaises(sp.Refused, sp.prompt_is_empty, "no box here\n")
        self.write_session(200, SID, "busy", "t1:@1.%1")
        with self.assertRaises(sp.Refused) as e:
            sp.rename_session(self.cfg, self.mac, SID, "X")
        self.assertEqual(str(e.exception), "busy")

    def test_unconfirmed_when_the_name_does_not_change(self):
        self.mac.tmux = lambda *a: (cp(SCREEN.format(draft="")) if a[0] == "capture-pane" else
                                    cp("t1|100|0") if a[0] == "display-message" else FakeMac.tmux(self.mac, *a))
        self.assertEqual(sp.rename_session(self.cfg, self.mac, SID, "Other", wait_s=1)["confirmed"], False)

    def test_refused_when_the_pane_is_not_this_session_or_in_copy_mode(self):
        for info, why in (("other|100|0", "not_found"), ("t1|999|0", "not_found"), ("t1|100|1", "no_prompt")):
            self.pane_info = info
            with self.assertRaises(sp.Refused) as e:
                sp.rename_session(self.cfg, self.mac, SID, "X")
            self.assertEqual(str(e.exception), why)
        self.assertFalse(any(c[:2] == ("tmux", "send-keys") for c in self.mac.calls))

    def test_closed_session_rename_changes_the_saved_name(self):
        sp.save_closed(self.cfg, [{"id": SID2, "name": "old", "cwd": self.tmp, "closed_at": 1}])
        self.assertEqual(sp.rename_session(self.cfg, self.mac, SID2, "new")["name"], "new")
        self.assertEqual(sp.load_closed(self.cfg)[0]["name"], "new")

    def test_bad_names(self):
        for bad in ("", "   ", "a" * 81, "x\x07y", None, "--dangerously-skip-permissions", "-n"):
            self.assertRaises(sp.Refused, sp.clean_name, bad)

    def test_rc_url(self):
        self.assertEqual(sp.rc_url("session_01U8VQWJsVSekfoWPDo6o9Dv"), "https://claude.ai/code/session_01U8VQWJsVSekfoWPDo6o9Dv")
        for bad in ("session_x", "javascript:alert(1)", None, "session_abc/../x"):
            self.assertEqual(sp.rc_url(bad), "")
        self.assertEqual(sp.state(self.cfg, self.mac)["open"][0]["rc_url"], "")   # fixture id is too short


class TestBulkAndResume(Base):
    def started(self, status="idle"):
        def go():
            self.mac.alive_pids |= {200}
            self.mac.sessions.add("t2")
            self.write_session(200, SID, status, "t2:@1.%1")
        return go

    def screen_ok(self):
        real = self.mac.tmux

        def tmux(*a):
            if a[0] == "display-message":
                return cp("t2|100|0\n")
            if a[0] == "capture-pane":
                return cp(SCREEN.format(draft=""))
            return real(*a)
        self.mac.tmux = tmux

    def test_busy_close_needs_force_and_is_marked(self):
        self.write_session(200, SID, "busy", "t1:@1.%1")
        with self.assertRaises(sp.Refused):
            sp.close_session(self.cfg, self.mac, SID)
        res = sp.close_session(self.cfg, self.mac, SID, force=True)
        self.assertTrue(res["was_busy"])
        e = sp.load_closed(self.cfg)[0]
        self.assertTrue(e["was_busy"])
        self.assertIn("was_busy_at", e)
        self.assertTrue(sp.state(self.cfg, self.mac)["closed"][0]["was_busy"])

    def test_reopen_of_a_busy_one_types_the_resume_message(self):
        self.cfg["resume_message"] = "seguir"
        self.write_session(200, SID, "busy", "t1:@1.%1")
        sp.close_session(self.cfg, self.mac, SID, force=True)
        self.mac.on_open = self.started()
        self.screen_ok()
        res = sp.reopen_session(self.cfg, self.mac, SID, wait_s=5)
        self.assertTrue(res["resumed"])
        self.assertIn(("tmux", "send-keys", "-t", "%1", "-l", "--", "seguir"), self.mac.calls)
        self.assertEqual(sp.load_closed(self.cfg), [])      # flag gone with the entry

    def test_reopen_of_an_idle_one_types_nothing(self):
        sp.close_session(self.cfg, self.mac, SID)
        self.mac.on_open = self.started()
        self.screen_ok()
        res = sp.reopen_session(self.cfg, self.mac, SID, wait_s=5)
        self.assertIsNone(res["resumed"])
        self.assertFalse(any(c[:2] == ("tmux", "send-keys") for c in self.mac.calls))

    def test_close_all_modes(self):
        self.write_session(200, SID, "busy", "t1:@1.%1")
        self.assertEqual([b["id"] for b in sp.busy_open(self.cfg, self.mac)], [SID])
        res = sp.close_all(self.cfg, self.mac, "idle", [SID])
        self.assertEqual((res["closed"], res["failed"]), ([], []))
        res = sp.close_all(self.cfg, self.mac, "all", [SID])                # busy but not shown as busy: refused
        self.assertEqual(res["failed"][0]["error"], "busy")
        self.assertEqual(sp.close_all(self.cfg, self.mac, "all", [SID2], [SID2])["closed"], [])   # not in the list
        res = sp.close_all(self.cfg, self.mac, "all", [SID], [SID])
        self.assertEqual([c["id"] for c in res["closed"]], [SID])
        self.assertTrue(res["closed"][0]["was_busy"])

    def test_close_all_can_be_stopped(self):
        res = sp.close_all(self.cfg, self.mac, "all", [SID], progress=lambda m: True)
        self.assertEqual((res["closed"], res["failed"][0]["error"]), ([], "stopped"))

    def test_close_all_goes_on_when_iterm_does_not_answer(self):
        self.mac.osa = lambda script, timeout=20: cp("", 1, "no answer")
        res = sp.close_all(self.cfg, self.mac, "all", [SID])
        self.assertEqual((res["failed"], [d["id"] for d in res["closed"]]), ([], [SID]))
        self.assertEqual(sp.load_closed(self.cfg)[0]["id"], SID)

    def test_single_close_has_no_batch(self):
        sp.close_session(self.cfg, self.mac, SID)
        self.assertNotIn("batch", sp.load_closed(self.cfg)[0])

    def test_close_all_stamps_a_batch(self):
        self.assertEqual(len(sp.close_all(self.cfg, self.mac, "all", [SID])["closed"]), 1)
        self.assertIsNotNone(sp.load_closed(self.cfg)[0].get("batch"))

    def test_reopen_all_only_reopens_the_newest_batch(self):
        sp.save_closed(self.cfg, [
            {"id": SID2, "name": "old", "cwd": "/no/such/folder", "closed_at": 1, "batch": 1},
            {"id": "c" * 8 + SID[8:], "name": "alone", "cwd": "/no/such/folder", "closed_at": 3},
            {"id": SID, "name": "Proj", "cwd": self.tmp, "closed_at": 2, "batch": 2}])
        self.mac.sessions.discard("t1")
        self.mac.alive_pids -= {200}
        self.mac.on_open = self.started()
        res = sp.reopen_all(self.cfg, self.mac)
        self.assertEqual(([r["id"] for r in res["reopened"]], res["failed"]), ([SID], []))
        self.assertEqual(sorted(e["name"] for e in sp.load_closed(self.cfg)), ["alone", "old"])

    def test_reopen_all_with_no_batch_does_nothing(self):
        sp.save_closed(self.cfg, [{"id": SID, "name": "Proj", "cwd": self.tmp, "closed_at": 2}])
        res = sp.reopen_all(self.cfg, self.mac)
        self.assertEqual((res["reopened"], res["failed"], res["message"]), ([], [], "nothing_from_close_all"))
        self.assertEqual(len(sp.load_closed(self.cfg)), 1)
        self.assertEqual(sp.reopen_all(self.cfg, self.mac)["reopened"], [])

    def test_reopen_all_goes_on_after_a_failure(self):
        sp.save_closed(self.cfg, [{"id": SID2, "name": "gone", "cwd": "/no/such/folder", "closed_at": 1, "batch": 5},
                                  {"id": SID, "name": "Proj", "cwd": self.tmp, "closed_at": 2, "batch": 5}])
        self.mac.sessions.discard("t1")
        self.mac.alive_pids -= {200}
        self.mac.on_open = self.started()
        res = sp.reopen_all(self.cfg, self.mac)
        self.assertEqual([f["error"] for f in res["failed"]], ["no_folder"])
        self.assertEqual([r["id"] for r in res["reopened"]], [SID])


class TestUpdater(unittest.TestCase):
    REPORT = ("installed: 2.1.300 (~/x)\nnpm dist-tags: latest 2.1.302\ntarget: 2.1.302 (latest)\n"
              "== LOCAL HITS (1): x ==\n- a\n== WEAK (0): y ==\nnone\n== OTHER LINES (2): z ==\n- b\n- c\n")

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.calls = []

    def cfg(self, **kw):
        c = {"claude_dir": self.tmp, "lang": "pt", "update_check": "/x/update_check.py", "update_cmd": "/x/upd",
             "update_force_args": ["--force"], "update_dry_args": ["--dry"], "update_dry_run": True,
             "classify_cmd": "claude", "state_dir": self.tmp}
        c.update(kw)
        return c

    def runner(self, report, groups):
        def run(cmd, timeout=30, **kw):
            self.calls.append(cmd)
            if cmd[-1].endswith("update_check.py"):
                return cp(report)
            return cp(groups)
        return run

    def wait(self, u):
        for _ in range(100):
            if u.info["state"] not in ("checking", "updating"):
                return u.info
            time.sleep(0.02)
        self.fail("still running")

    def test_parse(self):
        r = sp.parse_report(self.REPORT)
        self.assertEqual((r["installed"], r["target"], r["newer"], r["lines"]), ("2.1.300", "2.1.302", True, 3))
        self.assertFalse(sp.parse_report(self.REPORT.replace("2.1.302 (latest)", "2.1.300 (latest)"))["newer"])
        g = sp.parse_groups('noise {"verdict": "ok", "may_break": ["x"], "improves": [], "news": ["n"], "not_affect": 4} end')
        self.assertEqual((g["verdict"], g["may_break"], g["not_affect"]), ("ok", ["x"], 4))
        self.assertIsNone(sp.parse_groups("no json"))

    def test_check_sorts_into_groups(self):
        u = sp.Updater(self.cfg(), runner=self.runner(self.REPORT, '{"verdict":"v","may_break":[],"improves":["i"],"news":[],"not_affect":2}'))
        self.assertTrue(u.check())
        info = self.wait(u)
        self.assertEqual(info["state"], "ready")
        self.assertEqual(info["groups"]["improves"], ["i"])
        self.assertEqual(self.calls[1][:4], ["claude", "-p", "--tools", ""])
        self.assertIn("--strict-mcp-config", self.calls[1])
        self.assertIn("Brazilian Portuguese", self.calls[1][-1])

    def test_up_to_date_skips_the_sorting(self):
        rep = self.REPORT.replace("2.1.302 (latest)", "2.1.300 (latest)")
        u = sp.Updater(self.cfg(), runner=self.runner(rep, ""))
        u.check()
        self.assertFalse(self.wait(u)["newer"])
        self.assertEqual(len(self.calls), 1)

    def test_failed_check_is_an_error_not_up_to_date(self):
        # the script exits 2 with "target: unknown" when npm or the changelog could not be read
        rep = self.REPORT.replace("2.1.302 (latest)", "unknown (latest)")
        for code in (2, 0):
            u = sp.Updater(self.cfg(), runner=lambda cmd, timeout=30, _c=code, **kw: cp(rep, _c, "ERROR: need the target"))
            u.check()
            info = self.wait(u)
            self.assertEqual(info["state"], "error")
            self.assertIn("update_check_failed", info["msg"])

    def test_update_runs_the_command_with_dry_and_force_args(self):
        seen = []

        class P:
            def __init__(s, cmd, **kw):
                seen.append(cmd)
                s.stdout = iter(["line 1\n", "line 2\n"])

            def wait(s):
                return 0

            def poll(s):
                return 0
        u = sp.Updater(self.cfg(), runner=self.runner(self.REPORT, ""), popen=P)
        self.assertTrue(u.update(force=True))
        info = self.wait(u)
        self.assertEqual(seen[0], ["/x/upd", "--force", "--dry"])
        self.assertEqual((info["log"], info["rc"], info["dry_run"], info["new_version"]), (["line 1", "line 2"], 0, True, "2.1.300"))

    def test_no_update_cmd_no_button(self):
        u = sp.Updater(self.cfg(update_cmd=""))
        self.assertFalse(u.available())
        self.assertRaises(sp.Refused, u.update)

    def test_update_refused_when_a_newer_version_came_out(self):
        u = sp.Updater(self.cfg(), runner=self.runner(self.REPORT, ""))
        u.info = {"state": "ready", "target": "2.1.301"}
        self.assertRaises(sp.Refused, u.update, False, "2.1.300")
        self.assertTrue(u.update(False, "2.1.301"))      # the script now says 2.1.302: stops before running
        info = self.wait(u)
        self.assertEqual((info["state"], info["msg"]), ("error", "check_again"))

    def test_groups_must_be_lists(self):
        self.assertEqual(sp.parse_groups('{"may_break": "abc", "news": {"a": 1}}')["may_break"], [])


class TestAll(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.root = os.path.join(self.tmp, "Work Projects")
        self.cfg = sp.load_config(os.path.join(self.tmp, "none.json"))
        self.cfg.update(claude_dir=os.path.join(self.tmp, "claude"), state_dir=os.path.join(self.tmp, "state"),
                        all_root=self.root, robot_prompts=["Say only:"], auto_prompts=["resuming:"], hide_cwd=[])
        self.pdir = os.path.join(self.cfg["claude_dir"], "projects", sp.project_dir_name(self.root + "/app"))
        os.makedirs(self.pdir)

    def write(self, sid, lines):
        with open(os.path.join(self.pdir, sid + ".jsonl"), "w") as f:
            for m in lines:
                f.write(json.dumps(m) + "\n")

    def user(self, text, **kw):
        m = {"type": "user", "cwd": self.root + "/app", "entrypoint": "cli", "timestamp": "2026-12-07T10:00:00Z",
             "message": {"role": "user", "content": text}}
        m.update(kw)
        return m

    def test_dir_name(self):
        self.assertEqual(sp.project_dir_name("/Users/a/My.Projects"), "-Users-a-My-Projects")

    def test_index_query_robots_and_titles(self):
        self.write(SID, [self.user("resuming: from summary"), self.user("fix the login page"),
                         {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "x"}]}},
                         self.user("<local-command-caveat>x"), self.user("meta", isMeta=True),
                         {"type": "assistant", "timestamp": "2026-12-07T11:00:00Z"}])
        self.write(SID2, [self.user("run the pipeline", entrypoint="sdk-cli")])
        self.write("cccccccc-bbbb-cccc-dddd-eeeeeeeeeeee", [self.user("Say only: ok")])
        self.write("dddddddd-bbbb-cccc-dddd-eeeeeeeeeeee", [self.user("from the app", turnOrigin="sdk")])
        self.write("eeeeeeee-bbbb-cccc-dddd-eeeeeeeeeeee", [self.user("named"), {"type": "custom-title", "customTitle": "My title"}])
        idx = sp.AllIndex(self.cfg)
        idx.refresh()
        d = idx.query()
        self.assertEqual(d["total"], 2)
        self.assertEqual(d["hidden_robots"], 3)
        byid = {i["id"]: i for i in d["items"]}
        self.assertEqual(byid[SID]["title"], "fix the login page")      # auto prompt skipped
        self.assertEqual(byid[SID]["prompts"], 2)
        self.assertEqual(byid[SID]["folder"], "app")
        self.assertEqual(byid["eeeeeeee-bbbb-cccc-dddd-eeeeeeeeeeee"]["title"], "My title")
        reasons = sorted(i["robot"] for i in idx.query(robots=True)["items"] if i["robot"])
        self.assertEqual(reasons, ["headless (sdk-cli)", "no prompt typed", "robot prompt"])
        self.assertEqual(idx.query(q="LOGIN")["total"], 1)
        self.assertEqual(idx.query(folder="other")["total"], 0)
        self.assertEqual(idx.query(folder="")["total"], 0)          # "" is the top folder, not "any folder"
        g = idx.groups()
        self.assertEqual([(x["folder"], x["count"]) for x in g["groups"]], [("app", 2)])
        self.assertEqual(g["groups"][0]["newest"]["id"], SID)
        self.assertEqual(len(idx.query(limit=1)["items"]), 1)
        # saved and reloaded; an appended prompt is counted without reading the file again from the top
        idx2 = sp.AllIndex(self.cfg)
        self.assertEqual(len(idx2.rows), 5)
        with open(os.path.join(self.pdir, SID + ".jsonl"), "a") as f:
            f.write(json.dumps(self.user("one more")) + "\n")
        idx2.refresh()
        self.assertEqual({i["id"]: i for i in idx2.query()["items"]}[SID]["prompts"], 3)

    def test_hidden_folders_and_subsessions(self):
        self.cfg["hide_cwd"] = ["scratchpad", "/var/junk"]
        self.write(SID, [self.user("normal work")])
        self.write(SID2, [self.user("tmp thing", cwd=self.root + "/scratchpad/t")])
        self.write("cccccccc-bbbb-cccc-dddd-eeeeeeeeeeee", [{"type": "repl-mode", "replMode": True}, self.user("sub work")])
        idx = sp.AllIndex(self.cfg)
        idx.refresh()
        d = idx.query()
        self.assertEqual((d["total"], d["hidden_robots"]), (1, 2))
        self.assertEqual(sorted(i["robot"] for i in idx.query(robots=True)["items"] if i["robot"]),
                         ["subsession", "test folder"])
        self.cfg["hide_subsessions"] = False
        self.assertEqual(idx.query()["total"], 2)
        # a row indexed before 0.13.0 has no "repl": read from the transcript when first asked
        for r in idx.rows.values():
            r.pop("repl", None)
        self.cfg["hide_subsessions"] = True
        self.assertEqual(idx.query()["hidden_robots"], 2)

    def test_open_and_running_marks(self):
        self.write(SID, [self.user("hello")])
        idx = sp.AllIndex(self.cfg)
        idx.refresh()
        it = idx.query(open_ids={SID: "https://claude.ai/code/session_abcdefgh12"}, running={SID})["items"][0]
        self.assertTrue(it["open"] and it["running"])
        self.assertTrue(it["rc_url"].endswith("session_abcdefgh12"))


class TestPage(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(os.path.dirname(sp.__file__), "page.html"), encoding="utf-8") as f:
            self.html = f.read()

    def test_order_lists_first_dashboard_last(self):
        pos = [self.html.index(x) for x in ('id="suggest"', 'id="open"', 'id="closed"', 'id="bulk"', '<section id="mac"')]
        self.assertEqual(pos, sorted(pos))

    def test_buttons_change_before_the_network_call(self):
        # every button that calls the server shows its busy label first, and a slow answer gets a toast
        self.assertIn("function busyBtn", self.html)
        self.assertIn("async function slow", self.html)
        for call in ("act(kind==='open'?'close':'reopen',s.id,false,b)", "rename(s,rn)",
                     "$('b-sug'),L.closing", "$('b-closeall'),L.closing", "$('b-reopenall'),L.opening",
                     "busyBtn($('b-stop'),L.stopping)", "busyBtn($('b-closeall'),L.wait)"):
            self.assertIn(call, self.html)
        self.assertEqual(self.html.count("slow:'"), 2)  # en and pt

    def test_search_at_the_top_with_scope(self):
        # one search box above the tabs; scope Sessions / All / Both; bulk buttons hidden while searching
        pos = [self.html.index(x) for x in ('id="q"', 'id="scope"', 'role="tablist"', 'id="v-main"', 'id="v-all"')]
        self.assertEqual(pos, sorted(pos))
        for s in ('data-s="main"', 'data-s="all"', 'data-s="both"'):
            self.assertIn(s, self.html)
        self.assertNotIn('id="a-q"', self.html)
        # an X that clears the search, shown only with text, 44 px to tap
        self.assertIn('id="q-x" hidden', self.html)
        self.assertIn("#q-x{position:absolute;right:2px;top:50%;transform:translateY(-50%);width:44px;height:44px", self.html)
        self.assertIn("$('q-x').hidden=!$('q').value", self.html)
        self.assertIn("body.searching .tabs,body.searching #bulk,body.searching #mac,body.searching #b-sug", self.html)
        self.assertIn("st[k].filter(match)", self.html)
        for k in ("noMatch:'", "scMain:'", "scAll:'", "scBoth:'"):
            self.assertEqual(self.html.count(k), 2)  # en and pt

    def test_launch_agent_is_interactive(self):
        self.assertIn("<key>ProcessType</key><string>Interactive</string>", sp.PLIST)

    def test_text_fields_do_not_trigger_ios_zoom(self):
        # iOS Safari zooms in on focus when a field's font is under 16px, and does not zoom back
        self.assertIn("#sets input{font:inherit;font-size:16px", self.html)
        self.assertNotIn("maximum-scale", self.html)
        self.assertNotIn("user-scalable", self.html)


class TestBackground(Base):
    def sub(self, aid, lines, desc="Fix the page"):
        d = os.path.join(self.cfg["claude_dir"], "projects", "p", SID, "subagents")
        os.makedirs(d, exist_ok=True)
        open(os.path.join(self.cfg["claude_dir"], "projects", "p", SID + ".jsonl"), "a").close()
        with open(os.path.join(d, f"agent-{aid}.jsonl"), "w") as f:
            for m in lines:
                f.write(json.dumps(m) + "\n")
        with open(os.path.join(d, f"agent-{aid}.meta.json"), "w") as f:
            json.dump({"description": desc}, f)

    RUNNING = [{"type": "user", "message": {"content": "go"}},
               {"type": "assistant", "message": {"stop_reason": "tool_use", "content": [{"type": "tool_use", "id": "t"}]}}]
    DONE = RUNNING + [{"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t"}]}},
                      {"type": "assistant", "message": {"stop_reason": "end_turn", "content": [{"type": "text", "text": "ok"}]}}]

    def test_running_subagent_makes_an_idle_session_busy(self):
        self.sub("a1", self.RUNNING)
        s = sp.open_sessions(self.cfg, self.mac)[0]
        self.assertEqual(s["status"], "agent")
        self.assertEqual(s["bg"], [{"kind": "agent", "id": "a1", "desc": "Fix the page"}])
        self.mac.t = 1700000000 + 60 * 60
        sp.BG_CACHE.update(key=None)
        st = sp.state(self.cfg, self.mac)
        self.assertEqual(st["suggest"], [])                              # never suggested
        self.assertEqual(st["open"][0]["bg"][0]["desc"], "Fix the page")
        self.assertRaises(sp.Refused, sp.close_session, self.cfg, self.mac, SID)   # needs force like a busy one

    def test_finished_or_killed_subagent_does_not_count(self):
        self.sub("a1", self.DONE)
        self.assertEqual(sp.open_sessions(self.cfg, self.mac)[0]["status"], "idle")
        self.sub("a2", self.RUNNING)
        with open(os.path.join(self.cfg["claude_dir"], "projects", "p", SID + ".jsonl"), "w") as f:
            f.write(json.dumps({"type": "user", "message": {"content":
                    "<task-notification> <task-id>a2</task-id> <status>killed</status></task-notification>"}}) + "\n")
        sp.BG_CACHE.update(key=None)
        self.assertEqual(sp.open_sessions(self.cfg, self.mac)[0]["status"], "idle")

    def test_subagent_from_before_the_process_started_does_not_count(self):
        self.sub("a1", self.RUNNING)
        with open(os.path.join(self.cfg["claude_dir"], "sessions", "200.json")) as f:
            d = json.load(f)
        d["startedAt"] = (time.time() + 3600) * 1000
        with open(os.path.join(self.cfg["claude_dir"], "sessions", "200.json"), "w") as f:
            json.dump(d, f)
        self.assertEqual(sp.open_sessions(self.cfg, self.mac)[0]["status"], "idle")

    def test_background_command_counts_unless_ignored(self):
        self.mac.procs = lambda: {100: (1, 1, "zsh"), 150: (100, 1, "node launcher"), 200: (150, 1, "claude"),
                                  300: (200, 1, "/bin/zsh -c source /s.sh && export TOKEN=secret && eval 'gh run watch 5 | grep '\\''ok'\\''' < /dev/null && pwd -P >| /tmp/x"),
                                  301: (300, 1, "gh run watch 5"),
                                  310: (200, 1, "/bin/zsh -c eval 'npx -y lavish-axi poll x'"),
                                  311: (310, 1, "node /x/lavish-axi poll x"), 400: (1, 1, "other")}
        self.mac.writes = {"/tmp/k/s/tasks/bcmd.output": {300, 301}, "/tmp/k/s/tasks/blav.output": {310, 311},
                           "/tmp/k/s/other.log": {301}, "/tmp/elsewhere/tasks/bzz.output": {400}}
        s = sp.open_sessions(self.cfg, self.mac)[0]
        self.assertEqual((s["status"], s["bg"]), ("agent", [{"kind": "command", "id": "bcmd", "desc": "gh run watch 5 | grep 'ok'"}]))
        self.mac.writes.pop("/tmp/k/s/tasks/bcmd.output")
        sp.BG_CACHE.update(key=None)
        self.assertEqual(sp.open_sessions(self.cfg, self.mac)[0]["status"], "idle")   # only lavish left: ignored

    def test_shell_status_follows_the_background_check(self):
        self.write_session(200, SID, "shell", "t1:@1.%1")      # Claude Code: turn over, a background shell runs
        self.mac.procs = lambda: {200: (1, 1, "claude"), 310: (200, 1, "/bin/zsh -c eval 'npx -y lavish-axi poll x'"),
                                  311: (310, 1, "node /x/lavish-axi poll x"), 320: (200, 1, "/bin/zsh -c eval 'sleep 99'")}
        self.mac.writes = {"/tmp/k/s/tasks/blav.output": {310, 311}}
        self.assertEqual(sp.open_sessions(self.cfg, self.mac)[0]["status"], "idle")    # only an ignored listener
        self.mac.writes["/tmp/k/s/tasks/bslp.output"] = {320}
        sp.BG_CACHE.update(key=None)
        self.assertEqual(sp.open_sessions(self.cfg, self.mac)[0]["status"], "agent")   # a real command runs

    def turn(self, pending=None, ts="2023-11-14T22:20:00Z"):
        os.makedirs(os.path.join(self.cfg["claude_dir"], "projects", "p"), exist_ok=True)
        m = {"type": "system", "subtype": "turn_duration", "timestamp": ts}
        if pending:
            m["pendingBackgroundAgentCount"] = pending
        with open(os.path.join(self.cfg["claude_dir"], "projects", "p", SID + ".jsonl"), "a") as f:
            f.write(json.dumps({"type": "user", "message": {"content": "hi"}}) + "\n" + json.dumps(m) + "\n")

    def test_turn_end_count_wins_over_files(self):
        self.write_session(200, SID, "busy", "t1:@1.%1")       # status set at 1700000000 = 2023-11-14T22:13:20Z
        self.sub("a1", self.RUNNING)
        self.sub("a2", self.RUNNING, desc="Older one")
        self.turn(pending=1)                                   # ended after the status was set, 1 agent left
        s = sp.open_sessions(self.cfg, self.mac)[0]
        self.assertEqual((s["status"], len(s["bg"])), ("agent", 1))

    def test_stale_busy_with_nothing_left_is_idle(self):
        self.write_session(200, SID, "busy", "t1:@1.%1")
        self.sub("a1", self.DONE)
        self.turn()
        self.assertEqual(sp.open_sessions(self.cfg, self.mac)[0]["status"], "idle")

    def test_busy_set_after_the_turn_ended_stays_busy(self):
        self.write_session(200, SID, "busy", "t1:@1.%1")
        self.turn(ts="2023-11-14T22:00:00Z")                  # before the status change: a new turn is running
        self.assertEqual(sp.open_sessions(self.cfg, self.mac)[0]["status"], "busy")

    def test_turn_running_keeps_busy(self):
        self.write_session(200, SID, "busy", "t1:@1.%1")
        self.turn()
        with open(os.path.join(self.cfg["claude_dir"], "projects", "p", SID + ".jsonl"), "a") as f:
            f.write(json.dumps({"type": "user", "message": {"content": "next"}}) + "\n")
        self.assertEqual(sp.open_sessions(self.cfg, self.mac)[0]["status"], "busy")

    def test_bg_ignore_setting(self):
        self.assertEqual(sp.save_setting(self.cfg, "bg_ignore", [" lavish-axi poll ", "", "tail -f"]),
                         ["lavish-axi poll", "tail -f"])
        self.assertRaises(sp.Refused, sp.save_setting, self.cfg, "bg_ignore", "x")
        self.assertRaises(sp.Refused, sp.save_setting, self.cfg, "bg_ignore", [1])


class TestPackaging(unittest.TestCase):
    def test_versions_match(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, ".claude-plugin", "plugin.json")) as f:
            self.assertEqual(json.load(f)["version"], sp.VERSION)
        with open(os.path.join(root, "skills", "session-park", "SKILL.md")) as f:
            self.assertIn('version: "%s"' % sp.VERSION, f.read())


class TestSuggest(Base):
    def test_idle_long_enough_is_suggested(self):
        self.mac.t = 1700000000 + 11 * 60
        st = sp.state(self.cfg, self.mac)
        self.assertEqual([x["id"] for x in st["suggest"]], [SID])
        self.assertEqual(st["suggest"][0]["idle_s"], 660)
        self.assertEqual(st["settings"], {"suggest_idle_min": 10, "bg_ignore": ["lavish-axi poll"]})

    def test_recent_busy_or_protected_is_not(self):
        self.mac.t = 1700000000 + 9 * 60
        self.assertEqual(sp.state(self.cfg, self.mac)["suggest"], [])
        self.mac.t = 1700000000 + 60 * 60
        self.cfg["protect"] = ["Proj"]
        self.assertEqual(sp.state(self.cfg, self.mac)["suggest"], [])
        self.cfg["protect"] = []
        self.write_session(200, SID, "busy", "t1:@1.%1")
        self.assertEqual(sp.state(self.cfg, self.mac)["suggest"], [])

    def test_transcript_activity_counts(self):
        d = os.path.join(self.cfg["claude_dir"], "projects", "x")
        os.makedirs(d)
        p = os.path.join(d, SID + ".jsonl")
        open(p, "w").close()
        os.utime(p, (1700000000 + 600, 1700000000 + 600))
        self.mac.t = 1700000000 + 11 * 60
        self.assertEqual(sp.state(self.cfg, self.mac)["suggest"], [])

    def test_setting_is_saved_in_the_config_file(self):
        self.assertEqual(sp.save_setting(self.cfg, "suggest_idle_min", 25), 25)
        with open(self.cfg["config_file"]) as f:
            data = json.load(f)
        self.assertEqual(data["suggest_idle_min"], 25)
        self.assertEqual(data["access_emails"], ["me@example.com"])   # other keys kept
        self.assertEqual(sp.load_config(self.cfg["config_file"])["suggest_idle_min"], 25)
        for bad in (0, 1441, "10", True, None, float("nan"), float("inf")):
            with self.assertRaises(sp.Refused):
                sp.save_setting(self.cfg, "suggest_idle_min", bad)
        with self.assertRaises(sp.Refused):
            sp.save_setting(self.cfg, "port", 80)


class TestLoad(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "carga.jsonl")

    def line(self, ts, **kw):
        m = {"ts": ts, "load": [3.0, 2, 1], "swap_used_mb": 1000, "swap_total_mb": 4096,
             "cpu_top": [{"app": "claude", "cpu": 80.0, "mb": 900, "n": 3}],
             "mem_top": [{"app": "claude", "cpu": 80.0, "mb": 900, "n": 3}, {"app": "node", "cpu": 1.0, "mb": 100, "n": 9}]}
        m.update(kw)
        with open(self.path, "a") as f:
            f.write(json.dumps(m) + "\n")

    def test_missing_log_is_not_available(self):
        self.assertEqual(sp.LoadLog(self.path).series("1h"), {"available": False})

    def test_series_now_and_old_lines(self):
        now = 1_800_000_000
        self.line(now - 120)                                    # old carga-vigia: no cpu / pressure
        self.line(now - 60, cpu_pct=40.0, mem_free_pct=30, mem_pressure=2, mem_used_mb=6000, mem_total_mb=8192)
        lg = sp.LoadLog(self.path)
        d = lg.series("1h", now)
        self.assertTrue(d["available"])
        self.assertEqual(len(d["points"]), 2)
        self.assertIsNone(d["points"][0][1])
        self.assertEqual(d["points"][1][1:5], [40.0, 40.0, 70.0, 2])
        self.assertEqual(d["now"]["mem_pressure"], 2)
        self.assertEqual([a["app"] for a in d["now"]["apps"]], ["claude", "node"])
        # appended lines are read; a half-written line waits
        self.line(now, cpu_pct=60.0)
        with open(self.path, "a") as f:
            f.write('{"ts": 1')
        self.assertEqual(len(lg.series("1h", now)["points"]), 3)

    def test_odd_lines_are_skipped(self):
        now = 1_800_000_000
        with open(self.path, "w") as f:
            f.write('{"ts": 1e999}\n{"ts": %d, "load": 5, "mem_top": {}, "cpu_top": 3}\nnot json\n[1]\n' % (now - 30))
        d = sp.LoadLog(self.path).series("1h", now)
        self.assertEqual(len(d["points"]), 1)
        self.assertIsNone(d["now"]["load1"])
        self.assertEqual(d["now"]["apps"], [])

    def test_downsample_buckets(self):
        rows = [(1000 + i * 60, float(i), 50.0, 1 if i < 4 else 4, 100, 5000, 1.0) for i in range(10)]
        out = sp.downsample(rows, 300)
        self.assertEqual(len(out), 3)          # buckets 900, 1200, 1500
        self.assertEqual(out[0][2], 3.0)       # cpu max of the first bucket (i 0..3)
        self.assertEqual(out[0][1], 1.5)       # cpu average
        self.assertEqual((out[0][4], out[1][4]), (1, 4))   # worst pressure level of each bucket

    def test_rotated_log_is_read_again(self):
        self.line(1_800_000_000, cpu_pct=10.0)
        lg = sp.LoadLog(self.path)
        lg.series("1h", 1_800_000_000)
        os.remove(self.path)
        self.line(1_800_000_000, cpu_pct=20.0)       # same size; on Linux often the same inode too
        os.utime(self.path, ns=(os.stat(self.path).st_atime_ns, os.stat(self.path).st_mtime_ns + 10 ** 9))
        self.assertEqual(lg.series("1h", 1_800_000_000)["points"][-1][1], 20.0)

class TestIdea(Base):
    def setUp(self):
        super().setUp()
        self.cfg["idea_inbox"] = os.path.join(self.tmp, "inbox")

    def files(self):
        return sorted(os.listdir(self.cfg["idea_inbox"]))

    def test_writes_one_file_per_idea_never_over_another(self):
        p1 = sp.write_idea(self.cfg, self.tmp, "  call the\nsupplier  ")
        p2 = sp.write_idea(self.cfg, self.tmp, "call the supplier")
        self.assertNotEqual(p1, p2)
        self.assertEqual(len(self.files()), 2)
        self.assertTrue(all(f.endswith(".json") for f in self.files()))   # no temporary file left
        with open(p1, encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"folder": self.tmp, "text": "call the supplier", "source": "session-park"})
        self.assertEqual(oct(os.stat(p1).st_mode & 0o777), "0o600")

    def test_refuses_bad_folder_and_text(self):
        for folder in ("relative/path", os.path.join(self.tmp, "missing"), None, 3):
            with self.assertRaises(sp.Refused) as e:
                sp.write_idea(self.cfg, folder, "x")
            self.assertEqual(str(e.exception), "bad_folder")
        for text in ("", "   \n ", "x" * 1001, None):
            with self.assertRaises(sp.Refused) as e:
                sp.write_idea(self.cfg, self.tmp, text)
            self.assertEqual(str(e.exception), "bad_text")
        self.assertFalse(os.path.exists(self.cfg["idea_inbox"]) and self.files())
        sp.write_idea(self.cfg, self.tmp, "é" * 1000)   # 1000 characters is fine

    def test_default_inbox_is_the_plugins(self):
        cfg = dict(self.cfg, idea_inbox="")
        old = os.environ.pop("IDEA_SHELF_INBOX", None)
        try:
            self.assertEqual(sp.idea_inbox(cfg), os.path.join(sp.HOME, ".local", "share", "idea-shelf", "inbox"))
            os.environ["IDEA_SHELF_INBOX"] = "/x/inbox"
            self.assertEqual(sp.idea_inbox(cfg), "/x/inbox")
        finally:
            os.environ.pop("IDEA_SHELF_INBOX", None)
            if old is not None:
                os.environ["IDEA_SHELF_INBOX"] = old

    def test_http(self):
        import socket
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        self.cfg["port"] = port
        threading.Thread(target=sp.serve, args=(self.cfg, self.mac), daemon=True).start()
        base = f"http://127.0.0.1:{port}"
        for _ in range(50):
            try:
                urllib.request.urlopen(base + "/health", timeout=1)
                break
            except OSError:
                time.sleep(0.1)
        tok = sp.token(self.cfg)

        def post(body, token=tok):
            req = urllib.request.Request(base + "/api/idea", data=json.dumps(body).encode(), method="POST",
                                         headers={"Content-Type": "application/json", "X-CSRF-Token": token})
            try:
                with urllib.request.urlopen(req) as r:
                    return r.status, json.load(r)
            except urllib.error.HTTPError as e:
                return e.code, json.load(e)

        self.assertEqual(post({"folder": self.tmp, "text": "x"}, token="wrong")[0], 403)
        self.assertFalse(os.path.exists(self.cfg["idea_inbox"]))
        self.assertEqual(post({"folder": "nope", "text": "x"}), (400, {"error": "bad_folder"}))
        self.assertEqual(post({"folder": self.tmp, "text": ""}), (400, {"error": "bad_text"}))
        self.assertEqual(post({"folder": self.tmp, "text": "ideia " * 150}), (200, {"ok": True}))
        self.assertEqual(len(self.files()), 1)


FAKE_IDEAS = """
import json, os
CALLS = []
def store_file(folder):
    return os.path.join(folder, "idea-shelf_x.json") if os.path.isdir(folder) else None
def listing(folder, store_path=None, inbox=None):
    CALLS.append(("list", folder, store_path, inbox))
    return {"folder": folder, "ideas": [{"n": 1, "id": 7, "text": "add dark mode", "ext": False, "waiting_in_inbox": False}],
            "sends_waiting": []}
def send(folder, n, note="", expect_id=None, source="", store_path=None, inbox=None):
    CALLS.append(("send", folder, n, note, expect_id, source, inbox))
    if n != 1:
        raise ValueError("no idea number %d" % n)
    if expect_id not in (None, 7):
        raise ValueError("the list changed since you looked: list the ideas again")
    return {"file": "x"}
"""


class TestIdeaListSend(Base):
    def setUp(self):
        super().setUp()
        self.cfg["idea_inbox"] = os.path.join(self.tmp, "inbox")
        self.cfg["idea_shelf_ideas"] = os.path.join(self.tmp, "idea-shelf-ideas")
        with open(self.cfg["idea_shelf_ideas"], "w") as f:
            f.write(FAKE_IDEAS)
        sp._IDEAS_MOD.clear()

    def cli(self):
        return sp.ideas_cli(self.cfg)

    def test_lists_with_the_open_session(self):
        out = sp.folder_ideas(self.cfg, self.mac, self.tmp)
        self.assertEqual(out["ideas"][0]["text"], "add dark mode")
        self.assertEqual(out["open"]["name"], "Proj")   # the fake Mac has a session open in this folder
        self.assertIsNone(sp.folder_ideas(self.cfg, self.mac, os.path.join(self.tmp, "other"))["open"])
        self.assertEqual(self.cli().CALLS[0][3], self.cfg["idea_inbox"])
        self.assertTrue(self.cli().CALLS[0][2].startswith(os.path.join(self.cfg["claude_dir"], "plugins", "store")))

    def test_send_and_refusals(self):
        sp.send_idea(self.cfg, self.mac, self.tmp, 1, 7, "  start  with\ntests ")
        self.assertEqual(self.cli().CALLS[-1][:6], ("send", self.tmp, 1, "  start  with\ntests ", 7, "session-park"))
        cases = [((self.tmp, 2, None, ""), "bad_idea"), ((self.tmp, 1, 8, ""), "list_changed"),
                 ((self.tmp, 0, None, ""), "bad_idea"), ((self.tmp, True, None, ""), "bad_idea"),
                 ((self.tmp, 1, "7", ""), "bad_idea"), ((self.tmp, 1, None, "x" * 2001), "bad_note"),
                 (("rel/path", 1, None, ""), "bad_folder"), ((os.path.join(self.tmp, "no"), 1, None, ""), "bad_folder")]
        for args, why in cases:
            with self.assertRaises(sp.Refused) as e:
                sp.send_idea(self.cfg, self.mac, *args)
            self.assertEqual(str(e.exception), why, args)

    def test_no_plugin(self):
        self.cfg["idea_shelf_ideas"] = os.path.join(self.tmp, "missing")
        old = self.cfg["claude_dir"]
        self.cfg["claude_dir"] = os.path.join(self.tmp, "empty-claude")
        try:
            with self.assertRaises(sp.Refused) as e:
                sp.folder_ideas(self.cfg, self.mac, self.tmp)
            self.assertEqual(str(e.exception), "no_idea_shelf")
        finally:
            self.cfg["claude_dir"] = old

    def test_newest_plugin_version_found_in_the_cache(self):
        self.cfg["idea_shelf_ideas"] = ""
        for v in ("0.6.0", "0.10.1", "0.9.9"):
            d = os.path.join(self.cfg["claude_dir"], "plugins", "cache", "m", "idea-shelf", v, "bin")
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, "idea-shelf-ideas"), "w") as f:
                f.write(FAKE_IDEAS + "\nVERSION = %r\n" % v)
        self.assertEqual(self.cli().VERSION, "0.10.1")

    def test_http(self):
        import socket
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        self.cfg["port"] = port
        threading.Thread(target=sp.serve, args=(self.cfg, self.mac), daemon=True).start()
        base = f"http://127.0.0.1:{port}"
        for _ in range(50):
            try:
                urllib.request.urlopen(base + "/health", timeout=1)
                break
            except OSError:
                time.sleep(0.1)
        tok = sp.token(self.cfg)

        def post(path, body, token=tok):
            req = urllib.request.Request(base + path, data=json.dumps(body).encode(), method="POST",
                                         headers={"Content-Type": "application/json", "X-CSRF-Token": token})
            try:
                with urllib.request.urlopen(req) as r:
                    return r.status, json.load(r)
            except urllib.error.HTTPError as e:
                return e.code, json.load(e)

        self.assertEqual(post("/api/ideas", {"folder": self.tmp}, token="wrong")[0], 403)
        st, out = post("/api/ideas", {"folder": self.tmp})
        self.assertEqual((st, out["ideas"][0]["n"], out["open"]["name"]), (200, 1, "Proj"))
        self.assertEqual(post("/api/ideas", {"folder": "rel"}), (400, {"error": "bad_folder"}))
        self.assertEqual(post("/api/idea_send", {"folder": self.tmp, "n": 1, "id": 7, "note": "hi"}),
                         (200, {"ok": True, "reopening": False}))
        self.assertEqual(post("/api/idea_send", {"folder": self.tmp, "n": 1, "id": 9}), (400, {"error": "list_changed"}))
        self.assertEqual(post("/api/idea_send", {"folder": self.tmp, "n": 1, "reopen": "bad"}), (400, {"error": "bad id"}))
        self.assertEqual(post("/api/idea_send", {"folder": self.tmp, "n": 1, "id": 7}, token="wrong")[0], 403)


class TestIdeaPage(unittest.TestCase):
    def test_lightbulb_on_every_row_and_a_16px_textarea(self):
        with open(os.path.join(os.path.dirname(sp.__file__), "page.html"), encoding="utf-8") as f:
            html = f.read()
        for call in ("li.append(ideaBtn(s.cwd,", "li.append(ideaBtn(it.cwd,g.folder", "li.append(ideaBtn(it.cwd,it.title"):
            self.assertIn(call, html)
        self.assertIn("#mbody textarea{font:inherit;font-size:16px", html)   # no iOS zoom; dictation works in a textarea
        self.assertIn("post('api/idea',{folder:cwd,text:v})", html)
        for k in ("ideaQ:'", "ideaSaved:'", "bad_folder:'", "bad_text:'", "ideasQ:'", "notePh:'", "sendIdea:'",
                  "sentOpen:'", "send1:'", "sentLater:'", "sentReopen:'", "willReopen:'", "list_changed:'", "no_idea_shelf:'"):
            self.assertEqual(html.count(k), 2, k)  # en and pt
        self.assertIn("post('api/ideas',{folder:cwd})", html)
        self.assertIn("post('api/idea_send',{folder:cwd,n:i.n,id:i.id,note:note.value.trim(),reopen})", html)
        # the lightbulb box keeps the field for a new idea under the list
        box = html[html.index("async function ideaModal("):html.index("function newIdeaModal(")]
        self.assertIn("post('api/idea',{folder:cwd,text:v})", box)
        self.assertIn("send1:'", html)
        self.assertIn("ideaBtn(s.cwd,s.name||short(s.cwd),kind==='closed'?s.id:'')", html)


if __name__ == "__main__":
    unittest.main()
