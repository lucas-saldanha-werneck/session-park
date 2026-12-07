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
                       "port": 0, "load_log": os.path.join(self.tmp, "no-log.jsonl")}, f)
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
        req = urllib.request.Request(base + "/api/settings", data=json.dumps({"suggest_idle_min": 30}).encode(),
                                     method="POST", headers={"Content-Type": "application/json"})
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req)
        self.assertEqual(e.exception.code, 403)  # no CSRF token
        req.add_header("X-CSRF-Token", tok)
        self.assertEqual(json.load(urllib.request.urlopen(req))["settings"], {"suggest_idle_min": 30})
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
        self.assertIn(("tmux", "send-keys", "-t", "%1", "-l", "/rename New name"), self.mac.calls)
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
        self.assertEqual(st["settings"], {"suggest_idle_min": 10})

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


if __name__ == "__main__":
    unittest.main()
