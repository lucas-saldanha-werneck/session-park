"""session-park: close idle Claude Code terminal sessions (tmux inside iTerm2) and reopen them later,
in the same window position, with the same conversation and Remote Control on.

Close = save {conversation id, folder, name, tmux session, iTerm window bounds} to a state file, stop that
Claude process (SIGTERM, the conversation is kept on disk), kill only that tmux session and close only that
iTerm tab/window. Reopen = new iTerm window at the saved bounds running `claude --resume <id>` with Remote
Control (the user's `claude` command creates the tmux session, as when they open one by hand).

Python 3.9+ standard library only (macOS ships 3.9 as /usr/bin/python3).
"""
import json, os, re, secrets, shlex, signal, subprocess, sys, threading, time

HOME = os.path.expanduser("~")
ITERM_ID = "com.googlecode.iterm2"
VERSION = "0.1.1"

DEFAULTS = {
    "port": 4392,
    "lang": "en",
    # Host names the page may be reached by besides 127.0.0.1/localhost (e.g. a Cloudflare tunnel host).
    "allowed_hosts": [],
    # When the request comes through one of allowed_hosts, Cloudflare Access must have added this header with
    # one of these e-mails (a second lock in case the Access app is ever removed). Empty = not checked.
    "access_emails": [],
    # Sessions never offered for closing: match on name, folder or the start of the conversation id.
    "protect": [],
    # Command typed in the new iTerm window. {cwd} {id} {name} are shell-quoted.
    "reopen_cmd": "cd {cwd} && claude --resume {id} --remote-control {name} -n {name}",
    # Give the focus back to the app in front after a reopen (a new iTerm window brings iTerm forward).
    "keep_focus": True,
    "iterm_app": "/Applications/iTerm.app",
    "tmux": "",
    "claude_dir": "",
    "state_dir": "",
}


def config_path():
    return os.environ.get("SESSION_PARK_CONFIG") or os.path.join(HOME, ".config", "session-park", "config.json")


def load_config(path=None):
    cfg = dict(DEFAULTS)
    try:
        with open(path or config_path()) as f:
            cfg.update(json.load(f))
    except FileNotFoundError:
        pass
    cfg["claude_dir"] = cfg["claude_dir"] or os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(HOME, ".claude")
    cfg["state_dir"] = cfg["state_dir"] or os.path.join(HOME, ".local", "state", "session-park")
    if not cfg["tmux"]:
        cfg["tmux"] = next((p for p in ("/opt/homebrew/bin/tmux", "/usr/local/bin/tmux", "/usr/bin/tmux")
                            if os.path.exists(p)), "tmux")
    return cfg


def run(cmd, timeout=30, **kw):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, **kw)
    except (FileNotFoundError, PermissionError) as e:
        return subprocess.CompletedProcess(cmd, 127, "", str(e))
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 124, "", f"timeout after {timeout}s")


def write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp{os.getpid()}"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def log(cfg, msg):
    os.makedirs(cfg["state_dir"], exist_ok=True)
    with open(os.path.join(cfg["state_dir"], "session-park.log"), "a") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")


def as_str(s):
    """An AppleScript string literal."""
    return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'


class Mac:
    """Everything that touches the system. Tests replace it with a fake."""

    def __init__(self, cfg):
        self.cfg = cfg

    def osa(self, script, timeout=20):
        return run(["osascript", "-e", script], timeout=timeout)

    def tmux(self, *args):
        return run([self.cfg["tmux"], *args])

    def alive(self, pid):
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    def procs(self):
        """{pid: (ppid, rss_kb, args)}"""
        out = {}
        for l in run(["ps", "-axo", "pid=,ppid=,rss=,args="]).stdout.splitlines():
            p = l.split(None, 3)
            if len(p) >= 3 and p[0].isdigit() and p[1].isdigit() and p[2].isdigit():
                out[int(p[0])] = (int(p[1]), int(p[2]), p[3] if len(p) > 3 else "")
        return out

    def footprint_mb(self, pids):
        """Memory the processes really hold, compressed pages included (macOS `footprint`). Resident size (ps rss)
        undercounts a lot on a Mac under memory pressure: an idle Claude showed 112 MB rss and 561 MB footprint."""
        if not pids:
            return 0
        args = ["footprint"]
        for p in pids:
            args += ["-p", str(p)]
        out = run(args, timeout=30).stdout
        m = re.search(r"Summary Footprint:\s*([\d.]+)\s*([KMG]B)", out) or re.search(r"Footprint:\s*([\d.]+)\s*([KMG]B)", out)
        if not m:
            return None
        return round(float(m.group(1)) * {"KB": 1 / 1024, "MB": 1, "GB": 1024}[m.group(2)])

    def kill(self, pid, sig):
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            pass

    def sleep(self, s):
        time.sleep(s)

    def front_app(self):
        """Bundle id of the app in front (lsappinfo needs no Automation permission)."""
        asn = run(["lsappinfo", "front"]).stdout.strip()
        m = re.search(r'bundleID="([^"]+)"', run(["lsappinfo", "info", "-only", "bundleid", asn]).stdout) if asn else None
        return m.group(1) if m else None

    def activate(self, bundle_id):
        run(["open", "-b", bundle_id])

    def iterm_running(self):
        return run(["pgrep", "-x", "iTerm2"]).returncode == 0

    def launch_iterm(self):
        # a clean environment: windows of an iTerm started from here must not inherit tmux or Claude variables
        env = {k: v for k, v in os.environ.items() if not k.startswith(("TMUX", "CLAUDE")) and k not in ("NO_COLOR", "FORCE_COLOR")}
        run(["open", "-a", self.cfg["iterm_app"]], env=env)

    def now(self):
        return time.time()


# ---------- reading the sessions ----------

def session_files(cfg):
    d = os.path.join(cfg["claude_dir"], "sessions")
    try:
        names = sorted(os.listdir(d))
    except FileNotFoundError:
        return []
    out = []
    for n in names:
        if not re.fullmatch(r"\d+\.json", n):
            continue
        try:
            with open(os.path.join(d, n)) as f:
                out.append(json.load(f))
        except (OSError, ValueError):
            continue
    return out


def is_protected(cfg, s):
    for p in cfg.get("protect") or []:
        if p and (p == s.get("name") or p == s.get("cwd") or (s.get("id") or "").startswith(p)):
            return True
    return False


def open_sessions(cfg, mac):
    """Interactive Claude sessions running inside a tmux session (the only ones this tool can close)."""
    live = set(mac.tmux("list-sessions", "-F", "#{session_name}").stdout.split())
    out = []
    for d in session_files(cfg):
        pid, tm = d.get("pid"), d.get("tmux") or ""
        if d.get("kind") != "interactive" or not tm or not isinstance(pid, int) or not mac.alive(pid):
            continue
        tsess = tm.split(":", 1)[0]
        if tsess not in live:
            continue
        s = {"id": d.get("sessionId"), "pid": pid, "name": d.get("name") or os.path.basename(d.get("cwd") or ""),
             "cwd": d.get("cwd") or HOME, "tmux": tsess, "status": d.get("status") or "?",
             "rc": bool(d.get("bridgeSessionId")), "last": (d.get("updatedAt") or d.get("startedAt") or 0) / 1000}
        s["protected"] = is_protected(cfg, s)
        out.append(s)
    out.sort(key=lambda s: -s["last"])
    return out


def state_path(cfg):
    return os.path.join(cfg["state_dir"], "closed.json")


def load_closed(cfg):
    try:
        with open(state_path(cfg)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return []


def save_closed(cfg, items):
    write_json(state_path(cfg), items)


def transcript_mtime(cfg, sid):
    base = os.path.join(cfg["claude_dir"], "projects")
    try:
        for d in os.listdir(base):
            p = os.path.join(base, d, f"{sid}.jsonl")
            if os.path.exists(p):
                return os.path.getmtime(p)
    except OSError:
        pass
    return 0


def tree(procs, root):
    out, stack = [], [root]
    kids = {}
    for pid, (ppid, _, _) in procs.items():
        kids.setdefault(ppid, []).append(pid)
    while stack:
        x = stack.pop()
        if x in procs:
            out.append(x)
        stack += kids.get(x, [])
    return out


def rss_mb(procs, pids):
    return round(sum(procs[p][1] for p in pids if p in procs) / 1024)


# ---------- iTerm ----------

FIND_TTY_OSA = '''tell application "iTerm"
  repeat with w in windows
    repeat with t in tabs of w
      repeat with s in sessions of t
        if tty of s is {tty} then
          set b to bounds of w
          return (id of w as text) & "|" & (item 1 of b) & "," & (item 2 of b) & "," & (item 3 of b) & "," & (item 4 of b) & "|" & (count of tabs of w) & "|" & (count of sessions of t)
        end if
      end repeat
    end repeat
  end repeat
  return ""
end tell'''

CLOSE_TTY_OSA = '''tell application "iTerm"
  repeat with w in windows
    repeat with t in tabs of w
      repeat with s in sessions of t
        if tty of s is {tty} then
          close s
          return "closed"
        end if
      end repeat
    end repeat
  end repeat
  return "none"
end tell'''

NEW_WINDOW_OSA = '''tell application "iTerm"
  set w to (create window with default profile)
  set s to current session of w
  {bounds}
  tell s to write text {cmd}
  return (id of w as text) & "|" & (tty of s)
end tell'''


def parse_bounds(text):
    try:
        b = [int(float(x)) for x in text.split(",") if x.strip()]
        return b if len(b) == 4 else None
    except ValueError:
        return None


def window_of_tty(mac, tty):
    r = mac.osa(FIND_TTY_OSA.format(tty=as_str(tty)))
    if r.returncode != 0:
        # iTerm did not answer (a permission prompt waiting on screen, or iTerm busy). Stop here: going on would
        # lose the window position and leave an empty window behind.
        raise Refused("iterm_no_answer")
    parts = r.stdout.strip().split("|")
    if len(parts) != 4:
        return None
    return {"window": parts[0], "bounds": parse_bounds(parts[1]), "tabs": int(parts[2]), "panes": int(parts[3])}


def window_bounds(mac, wid):
    return parse_bounds(mac.osa(f'tell application "iTerm" to get bounds of (first window whose id is {int(wid)})').stdout)


def window_exists(mac, wid):
    r = mac.osa(f'tell application "iTerm" to get id of (windows whose id is {int(wid)})')
    return r.returncode == 0 and r.stdout.strip() != ""


# ---------- close ----------

class Refused(Exception):
    pass


def close_session(cfg, mac, sid, progress=lambda m: None):
    sessions = {s["id"]: s for s in open_sessions(cfg, mac)}
    s = sessions.get(sid)
    if not s:
        raise Refused("not_found")
    if s["protected"]:
        raise Refused("protected")
    if s["status"] != "idle":
        raise Refused("busy")
    panes = [l.split("|") for l in mac.tmux("list-panes", "-s", "-t", f"={s['tmux']}", "-F",
                                             "#{pane_pid}|#{pane_current_path}").stdout.split("\n") if "|" in l]
    if len(panes) != 1:
        raise Refused("several_panes")
    procs = mac.procs()
    pids = tree(procs, int(panes[0][0]))
    if s["pid"] not in pids:
        raise Refused("not_found")
    ram = mac.footprint_mb(pids)
    if ram is None:
        ram = rss_mb(procs, pids)
    clients = [l.strip() for l in mac.tmux("list-clients", "-t", f"={s['tmux']}", "-F", "#{client_tty}").stdout.splitlines() if l.strip()]
    win = None
    for tty in clients:
        win = window_of_tty(mac, tty)
        if win:
            win["tty"] = tty
            break
    entry = {"id": sid, "name": s["name"], "cwd": s["cwd"], "tmux": s["tmux"], "rc": s["rc"],
             "bounds": win["bounds"] if win else None, "closed_at": mac.now(), "last": s["last"], "ram_mb": ram}
    items = [x for x in load_closed(cfg) if x["id"] != sid] + [entry]
    save_closed(cfg, items)  # saved BEFORE anything is stopped: a crash below loses nothing
    log(cfg, f"close {sid[:8]} {s['name']!r} tmux={s['tmux']} window={win and win['window']} bounds={entry['bounds']} rss={ram}MB")
    # Last check right before stopping: a reply may have started meanwhile.
    again = {x["id"]: x for x in open_sessions(cfg, mac)}.get(sid)
    if not again or again["status"] != "idle":
        save_closed(cfg, [x for x in items if x["id"] != sid])
        raise Refused("busy" if again else "not_found")
    progress("stopping")
    mac.kill(s["pid"], signal.SIGTERM)
    for _ in range(40):
        if not mac.alive(s["pid"]):
            break
        mac.sleep(0.5)
    else:
        mac.kill(s["pid"], signal.SIGKILL)
        log(cfg, f"close {sid[:8]}: Claude did not exit in 20 s after SIGTERM; sent SIGKILL")
    mac.sleep(1)
    # Only this session; never kill-server. "=" makes tmux match the exact name.
    mac.tmux("kill-session", "-t", f"={s['tmux']}")
    if win:
        mac.sleep(0.5)
        r = mac.osa(CLOSE_TTY_OSA.format(tty=as_str(win["tty"])))
        if r.returncode != 0:
            log(cfg, f"close {sid[:8]}: could not close the iTerm tab: {r.stderr.strip()[:200]}")
    gone = [p for p in pids if mac.alive(p)]
    for _ in range(10):  # child processes (MCP servers) can take a few seconds to exit after the hangup
        if not gone:
            break
        mac.sleep(0.5)
        gone = [p for p in gone if mac.alive(p)]
    still = s["tmux"] in mac.tmux("list-sessions", "-F", "#{session_name}").stdout.split()
    entry["closed_at"] = mac.now()
    save_closed(cfg, [x for x in load_closed(cfg) if x["id"] != sid] + [entry])
    log(cfg, f"closed {sid[:8]}: processes left={len(gone)} tmux left={still} freed~{ram}MB")
    return {"id": sid, "ram_mb": ram, "bounds": entry["bounds"], "window": win and win["window"],
            "left_processes": len(gone), "tmux_left": still}


# ---------- reopen ----------

def reopen_cmd(cfg, e):
    q = shlex.quote
    return cfg["reopen_cmd"].format(cwd=q(e["cwd"]), id=q(e["id"]), name=q(e.get("name") or os.path.basename(e["cwd"])))


def reopen_session(cfg, mac, sid, progress=lambda m: None, wait_s=90):
    items = load_closed(cfg)
    e = next((x for x in items if x["id"] == sid), None)
    if not e:
        raise Refused("not_found")
    if any(s["id"] == sid for s in open_sessions(cfg, mac)):
        save_closed(cfg, [x for x in items if x["id"] != sid])
        raise Refused("already_open")
    if not os.path.isdir(e["cwd"]):
        raise Refused("no_folder")
    if not mac.iterm_running():
        mac.launch_iterm()
        for _ in range(60):
            if mac.osa('tell application "iTerm" to count windows', 5).returncode == 0:
                break
            mac.sleep(1)
    b = e.get("bounds")
    bline = f"set bounds of w to {{{b[0]}, {b[1]}, {b[2]}, {b[3]}}}" if b else ""
    progress("opening")
    t0 = mac.now()
    front = mac.front_app() if cfg.get("keep_focus", True) else None
    r = mac.osa(NEW_WINDOW_OSA.format(bounds=bline, cmd=as_str(reopen_cmd(cfg, e))))
    # A new iTerm window brings iTerm to the front; give the focus back to the app the user (or another
    # automation) was in, so a reopen from the phone does not take keystrokes away from it.
    if front and front != ITERM_ID:
        mac.sleep(0.3)
        mac.activate(front)
    if r.returncode != 0:
        raise Refused("iterm_failed:" + r.stderr.strip()[:200])
    wid, _, tty = r.stdout.strip().partition("|")
    log(cfg, f"reopen {sid[:8]} {e.get('name')!r} -> window {wid} {tty}")
    found = None
    for _ in range(int(wait_s)):
        mac.sleep(1)
        found = next((s for s in open_sessions(cfg, mac) if s["id"] == sid), None)
        if found and found["rc"]:
            break
    got = window_bounds(mac, wid) if wid.isdigit() else None
    if b and got and got != b:  # the window can move when the program starts; put it back once
        mac.osa(f'tell application "iTerm" to set bounds of (first window whose id is {int(wid)}) to {{{b[0]}, {b[1]}, {b[2]}, {b[3]}}}')
        got = window_bounds(mac, wid)
    if not found:
        # Undo the window we opened, so a late start cannot leave a second Claude on the same conversation
        # when the user presses Reopen again: kill the tmux session attached to its tab, then close the tab.
        for l in mac.tmux("list-clients", "-F", "#{client_tty}|#{session_name}").stdout.splitlines():
            ctty, _, tsess = l.partition("|")
            if ctty == tty and tsess:
                mac.tmux("kill-session", "-t", f"={tsess}")
        mac.sleep(1)
        mac.osa(CLOSE_TTY_OSA.format(tty=as_str(tty)))
        log(cfg, f"reopen {sid[:8]}: no live session with this id after {wait_s}s; window closed, kept in the closed list")
        raise Refused("did_not_start")
    save_closed(cfg, [x for x in load_closed(cfg) if x["id"] != sid])
    secs = round(mac.now() - t0)
    log(cfg, f"reopened {sid[:8]} in {secs}s rc={found['rc']} bounds saved={b} now={got}")
    return {"id": sid, "window": wid, "bounds_saved": b, "bounds_now": got, "rc": found["rc"], "seconds": secs,
            "pid": found["pid"], "tmux": found["tmux"]}


def forget(cfg, sid):
    items = load_closed(cfg)
    if not any(x["id"] == sid for x in items):
        raise Refused("not_found")
    save_closed(cfg, [x for x in items if x["id"] != sid])
    log(cfg, f"forgot {sid[:8]}")


def state(cfg, mac):
    opened = open_sessions(cfg, mac)
    ids = {s["id"] for s in opened}
    closed = []
    for e in sorted(load_closed(cfg), key=lambda x: -x.get("closed_at", 0)):
        if e["id"] in ids:  # reopened by other means: it is open again
            continue
        c = dict(e)
        c["last"] = max(e.get("last") or 0, transcript_mtime(cfg, e["id"]))
        closed.append(c)
    return {"open": [{k: s[k] for k in ("id", "name", "cwd", "status", "rc", "last", "protected")} for s in opened],
            "closed": [{k: c.get(k) for k in ("id", "name", "cwd", "closed_at", "last", "ram_mb")} for c in closed]}


# ---------- web server ----------

def token(cfg):
    p = os.path.join(cfg["state_dir"], "csrf-token")
    try:
        with open(p) as f:
            t = f.read().strip()
            if len(t) >= 32:
                return t
    except OSError:
        pass
    t = secrets.token_urlsafe(32)
    os.makedirs(cfg["state_dir"], exist_ok=True)
    with open(p, "w") as f:
        f.write(t)
    os.chmod(p, 0o600)
    return t


def host_ok(cfg, host):
    h = (host or "").lower()
    local = {f"127.0.0.1:{cfg['port']}", f"localhost:{cfg['port']}"}
    return h in local or h in [x.lower() for x in cfg["allowed_hosts"]]


def check_request(cfg, method, headers, tok):
    """None when the request may go on, else the reason (HTTP 403)."""
    host = (headers.get("Host") or "").lower()
    if not host_ok(cfg, host):
        return "host"
    if host in [x.lower() for x in cfg["allowed_hosts"]] and cfg["access_emails"]:
        mail = (headers.get("Cf-Access-Authenticated-User-Email") or "").lower()
        if mail not in [x.lower() for x in cfg["access_emails"]]:
            return "access"
    if method == "POST":
        if not secrets.compare_digest(headers.get("X-CSRF-Token") or "", tok):
            return "csrf"
        origin = headers.get("Origin")
        if origin:
            allowed = {f"http://127.0.0.1:{cfg['port']}", f"http://localhost:{cfg['port']}"} | {f"https://{h}" for h in cfg["allowed_hosts"]}
            if origin.lower() not in {a.lower() for a in allowed}:
                return "origin"
        if not (headers.get("Content-Type") or "").startswith("application/json"):
            return "type"
    return None


class Jobs:
    def __init__(self):
        self.lock = threading.Lock()
        self.job = None

    def start(self, action, sid, fn):
        with self.lock:
            if self.job and self.job["state"] == "running":
                return False
            self.job = {"action": action, "id": sid, "state": "running", "step": "", "msg": "", "result": None,
                        "started": time.time()}
        job = self.job

        def go():
            try:
                job["result"] = fn(lambda m: job.__setitem__("step", m))
                job["state"] = "ok"
            except Refused as e:
                job["state"], job["msg"] = "refused", str(e)
            except Exception as e:  # noqa: BLE001 - report anything to the page
                job["state"], job["msg"] = "error", f"{type(e).__name__}: {e}"[:300]
            job["ended"] = time.time()
        threading.Thread(target=go, daemon=True).start()
        return True


def page_html(cfg, tok):
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "page.html")) as f:
        html = f.read()
    conf = json.dumps({"lang": cfg["lang"], "token": tok, "version": VERSION}).replace("<", "\\u003c")
    return html.replace("__SP_CONFIG__", conf)


def serve(cfg, mac=None):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    mac = mac or Mac(cfg)
    tok = token(cfg)
    jobs = Jobs()

    class H(BaseHTTPRequestHandler):
        server_version = "session-park"

        def log_message(self, *a):
            pass

        def send(self, code, body, ctype="application/json"):
            data = body if isinstance(body, bytes) else (json.dumps(body) if ctype == "application/json" else body).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype + "; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            why = check_request(cfg, "GET", self.headers, tok)
            if why:
                return self.send(403, {"error": why})
            path = self.path.split("?")[0]
            if path == "/":
                return self.send(200, page_html(cfg, tok), "text/html")
            if path == "/health":
                return self.send(200, {"ok": True, "version": VERSION})
            if path == "/api/state":
                st = state(cfg, mac)
                st["job"] = jobs.job
                return self.send(200, st)
            self.send(404, {"error": "not found"})

        def do_POST(self):
            why = check_request(cfg, "POST", self.headers, tok)
            if why:
                return self.send(403, {"error": why})
            try:
                n = min(int(self.headers.get("Content-Length") or 0), 4096)
                sid = str(json.loads(self.rfile.read(n) or b"{}").get("id") or "")
            except (ValueError, AttributeError):
                return self.send(400, {"error": "bad json"})
            if not re.fullmatch(r"[0-9a-f-]{36}", sid):
                return self.send(400, {"error": "bad id"})
            path = self.path.split("?")[0]
            if path == "/api/close":
                fn = lambda p: close_session(cfg, mac, sid, p)  # noqa: E731
            elif path == "/api/reopen":
                fn = lambda p: reopen_session(cfg, mac, sid, p)  # noqa: E731
            elif path == "/api/forget":
                try:
                    forget(cfg, sid)
                    return self.send(200, {"ok": True})
                except Refused as e:
                    return self.send(409, {"error": str(e)})
            else:
                return self.send(404, {"error": "not found"})
            if not jobs.start(path.rsplit("/", 1)[1], sid, fn):
                return self.send(409, {"error": "job_running"})
            self.send(202, {"ok": True})

    srv = ThreadingHTTPServer(("127.0.0.1", int(cfg["port"])), H)
    log(cfg, f"serving on 127.0.0.1:{cfg['port']} (v{VERSION})")
    srv.serve_forever()


# ---------- command line ----------

LABEL = "com.session-park.server"

PLIST = '''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
 <key>Label</key><string>{label}</string>
 <key>ProgramArguments</key><array><string>/usr/bin/python3</string><string>{exe}</string><string>serve</string></array>
 <key>RunAtLoad</key><true/>
 <key>KeepAlive</key><true/>
 <key>EnvironmentVariables</key><dict><key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string></dict>
 <key>StandardOutPath</key><string>{logs}/session-park.out.log</string>
 <key>StandardErrorPath</key><string>{logs}/session-park.out.log</string>
</dict></plist>
'''


def install(cfg, exe):
    plist = os.path.join(HOME, "Library", "LaunchAgents", f"{LABEL}.plist")
    with open(plist, "w") as f:
        f.write(PLIST.format(label=LABEL, exe=exe, logs=os.path.join(HOME, "Library", "Logs")))
    uid = os.getuid()
    run(["launchctl", "bootout", f"gui/{uid}/{LABEL}"])
    r = run(["launchctl", "bootstrap", f"gui/{uid}", plist])
    print(f"wrote {plist}; bootstrap: {'ok' if r.returncode == 0 else r.stderr.strip()}")
    print(f"page: http://127.0.0.1:{cfg['port']}/")
    return r.returncode


def fmt_age(t):
    if not t:
        return "?"
    m = int((time.time() - t) / 60)
    return f"{m} min" if m < 120 else f"{m // 60} h"


def main(argv=None):
    a = list(sys.argv[1:] if argv is None else argv)
    cfg = load_config()
    cmd = a[0] if a else "list"
    if cmd in ("-h", "--help", "help"):
        print("usage: session-park [list | close <id> | reopen <id> | forget <id> | serve | install | --version]")
        return 0
    if cmd == "--version":
        print(VERSION)
        return 0
    mac = Mac(cfg)
    if cmd == "list":
        st = state(cfg, mac)
        print("open:")
        for s in st["open"]:
            flag = " (protected)" if s["protected"] else ""
            print(f"  {s['id']}  {s['status']:5}  rc={'on' if s['rc'] else 'off'}  {fmt_age(s['last']):>7}  {s['name']}{flag}")
        print("closed:")
        for c in st["closed"]:
            print(f"  {c['id']}  closed {fmt_age(c['closed_at'])} ago  {c['name']}")
        return 0
    if cmd in ("close", "reopen", "forget") and len(a) == 2:
        try:
            if cmd == "forget":
                forget(cfg, a[1])
                res = {"ok": True}
            else:
                res = (close_session if cmd == "close" else reopen_session)(cfg, mac, a[1], lambda m: print("..", m))
        except Refused as e:
            print(f"refused: {e}")
            return 1
        print(json.dumps(res, indent=1))
        return 0
    if cmd == "serve":
        serve(cfg, mac)
        return 0
    if cmd == "install":
        return install(cfg, os.path.realpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "bin", "session-park")))
    print(f"unknown command: {' '.join(a)} (see --help)")
    return 2
