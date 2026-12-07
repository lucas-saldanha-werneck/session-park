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

    def tmux(self, *args):
        self.calls.append(("tmux",) + args)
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
                       "port": 0}, f)
        self.cfg = sp.load_config(cfgfile)
        os.makedirs(os.path.join(self.cfg["claude_dir"], "sessions"))
        self.write_session(200, SID, "idle", "t1:@1.%1")
        self.mac = FakeMac(self.cfg)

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

    def test_iterm_not_answering_stops_before_anything(self):
        real = self.mac.osa
        self.mac.osa = lambda script, timeout=20: cp("", 1, "AppleEvent timed out (-1712)") if "tty of s is" in script else real(script)
        with self.assertRaises(sp.Refused) as e:
            sp.close_session(self.cfg, self.mac, SID)
        self.assertEqual(str(e.exception), "iterm_no_answer")
        self.assertFalse([c for c in self.mac.calls if c[0] == "kill" or c[:2] == ("tmux", "kill-session")])
        self.assertEqual(sp.load_closed(self.cfg), [])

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


if __name__ == "__main__":
    unittest.main()
