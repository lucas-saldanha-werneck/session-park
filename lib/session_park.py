"""session-park: close idle Claude Code terminal sessions (tmux inside iTerm2) and reopen them later,
in the same window position, with the same conversation and Remote Control on.

Close = save {conversation id, folder, name, tmux session, iTerm window bounds} to a state file, stop that
Claude process (SIGTERM, the conversation is kept on disk), kill only that tmux session and close only that
iTerm tab/window. Reopen = new iTerm window at the saved bounds running `claude --resume <id>` with Remote
Control (the user's `claude` command creates the tmux session, as when they open one by hand).

Python 3.9+ standard library only (macOS ships 3.9 as /usr/bin/python3).
"""
import fnmatch, glob, json, math, os, re, secrets, shlex, signal, subprocess, sys, tempfile, threading, time, urllib.parse

HOME = os.path.expanduser("~")
# One writer at a time for the state and config files and for keys typed into a pane (the server is threaded).
LOCK = threading.RLock()
CONFIG_LOCK = threading.Lock()
SEEN_LOCK = threading.Lock()
ITERM_ID = "com.googlecode.iterm2"
VERSION = "0.15.0"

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
    # JSON-lines log of carga-vigia (mac-remote plugin) for the CPU/memory charts. "off" hides the charts.
    "load_log": "",
    # "Suggested to close": open sessions idle (not working) for at least this many minutes. Set from the page.
    "suggest_idle_min": 10,
    # Typed into a session that was closed while working, once it is back and ready ("" = nothing).
    "resume_message": "continue",
    # "Check and update Claude Code" button. update_check: the update-check plugin's script ("" = newest one in the
    # plugin cache). update_cmd: the command that updates Claude Code ("" hides the button). classify_cmd: a
    # `claude`-like command run with -p to sort the changelog into four groups ("" = show the raw report).
    "update_check": "",
    "update_cmd": "",
    "update_force_args": [],
    "update_dry_args": [],
    "update_dry_run": False,
    "classify_cmd": "claude",
    # "All" tab: every conversation whose folder is inside this one ("" = your home folder).
    "all_root": "",
    # Background commands whose command line contains one of these never make a session count as working
    # (long-lived listeners). Editable in the page settings.
    "bg_ignore": ["lavish-axi poll"],
    # Conversations whose first typed prompt starts with one of these are robots (tests, pipelines).
    "robot_prompts": [],
    # Hidden like the test folders (reason "robot"): sessions whose very first message starts with one of these. A slash
    # command is written as "/name" ("/plugin:command"), anything else is the start of the typed text. [] hides nothing.
    "hide_first_prompts": [],
    # Hidden from the lists (and counted as "N hidden", one tap shows them): sessions whose folder matches one of
    # these. A pattern starting with "/" is a folder and everything under it; any other is a folder name that may
    # appear anywhere in the path (* and ? allowed). [] hides nothing.
    "hide_cwd": ["/tmp", "/private/tmp", "/var/folders", "/private/var/folders", "scratchpad", "_wip", "_linux-test"],
    # Subsessions (claude-sub, Code Mode) are hidden the same way. false shows them.
    "hide_subsessions": True,
    # Prompts typed by automation into a person's session (e.g. an auto-resume hook): never used as the title.
    "auto_prompts": [],
    # Lightbulb button: where an idea for a session's folder is left for the idea-shelf plugin ("" = $IDEA_SHELF_INBOX,
    # or ~/.local/share/idea-shelf/inbox, the plugin's default).
    "idea_inbox": "",
    # The idea-shelf plugin's idea-shelf-ideas command (0.6.0 or later), used to list a folder's ideas and send one to
    # its session ("" = the newest one in the plugin cache).
    "idea_shelf_ideas": "",
}

# Settings the page may change (written back to the config file): key -> (min, max)
SETTINGS = {"suggest_idle_min": (1, 1440), "bg_ignore": "list"}


def config_path():
    return os.environ.get("SESSION_PARK_CONFIG") or os.path.join(HOME, ".config", "session-park", "config.json")


def load_config(path=None):
    cfg = dict(DEFAULTS)
    cfg["config_file"] = path or config_path()
    try:
        with open(cfg["config_file"]) as f:
            cfg.update(json.load(f))
    except FileNotFoundError:
        pass
    cfg["claude_dir"] = cfg["claude_dir"] or os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(HOME, ".claude")
    cfg["state_dir"] = cfg["state_dir"] or os.path.join(HOME, ".local", "state", "session-park")
    cfg["load_log"] = os.path.expanduser(cfg["load_log"] or os.path.join(HOME, "Library", "Logs", "carga-vigia", "carga.jsonl"))
    if not cfg["tmux"]:
        cfg["tmux"] = next((p for p in ("/opt/homebrew/bin/tmux", "/usr/local/bin/tmux", "/usr/bin/tmux")
                            if os.path.exists(p)), "tmux")
    return cfg


def run(cmd, timeout=30, **kw):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout, **kw)
    except (FileNotFoundError, PermissionError) as e:
        return subprocess.CompletedProcess(cmd, 127, "", str(e))
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 124, "", f"timeout after {timeout}s")


def save_setting(cfg, key, value):
    """Validate one page setting, write it into the config file (other keys kept) and into cfg."""
    if SETTINGS.get(key) == "list":     # list of short strings, e.g. bg_ignore
        if not isinstance(value, list) or len(value) > 30 or any(not isinstance(x, str) or len(x) > 200 for x in value):
            raise Refused("bad_setting")
        value = [x.strip() for x in value if x.strip()]
    else:
        if key not in SETTINGS or isinstance(value, bool) or not isinstance(value, (int, float)) \
                or not math.isfinite(value):
            raise Refused("bad_setting")
        lo, hi = SETTINGS[key]
        value = int(value)
        if not lo <= value <= hi:
            raise Refused("bad_setting")
    try:
        with open(cfg["config_file"]) as f:
            data = json.load(f)
    except FileNotFoundError:
        data = {}
    except ValueError:
        raise Refused("config_unreadable")
    data[key] = value
    os.makedirs(os.path.dirname(cfg["config_file"]) or ".", exist_ok=True)
    write_json(cfg["config_file"], data)
    cfg[key] = value
    return value


def write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", prefix=os.path.basename(path) + ".")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=1)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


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
        for l in run(["ps", "-axwwo", "pid=,ppid=,rss=,args="]).stdout.splitlines():
            p = l.split(None, 3)
            if len(p) >= 3 and p[0].isdigit() and p[1].isdigit() and p[2].isdigit():
                out[int(p[0])] = (int(p[1]), int(p[2]), p[3] if len(p) > 3 else "")
        return out

    def open_writes(self, pids):
        """{path: {pid, ...}} of the files the processes hold open for writing."""
        if not pids:
            return {}
        out, pid, mode = {}, None, ""
        r = run(["lsof", "-nP", "-a", "-p", ",".join(map(str, sorted(pids))), "-Fpan"], timeout=15)
        for line in r.stdout.splitlines():
            if line[:1] == "p" and line[1:].isdigit():
                pid = int(line[1:])
            elif line[:1] == "a":
                mode = line[1:]
            elif line[:1] == "n" and ("w" in mode or "u" in mode):
                out.setdefault(line[1:], set()).add(pid)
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

    def tty_procs(self, tty):
        """Command names of the processes on a terminal device (e.g. "/dev/ttys005")."""
        r = run(["ps", "-t", tty.replace("/dev/", ""), "-o", "comm="], timeout=10)
        return [os.path.basename(l.strip()).lstrip("-") for l in r.stdout.splitlines() if l.strip()]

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


def rc_url(bridge):
    """Remote Control link of a session (claude.ai/code/* is a universal link for the iOS Claude app)."""
    return f"https://claude.ai/code/{bridge}" if isinstance(bridge, str) and re.fullmatch(r"session_[A-Za-z0-9]{8,64}", bridge) else ""


def clean_name(name):
    """A session name the page may set: one line, printable, 1-80 characters."""
    name = " ".join(str(name or "").split())
    # a leading "-" would reach `claude` as an option on Reopen (shlex.quote leaves it bare)
    if not name or len(name) > 80 or name.startswith("-") or any(ord(c) < 32 or ord(c) == 127 for c in name):
        raise Refused("bad_name")
    return name


def prompt_is_empty(screen):
    """Refuse unless the pane shows Claude Code's input box with nothing typed in it: typing `/rename` after a
    draft would send the draft as a message. The box is the last `❯` line right under a ─── rule."""
    lines = screen.rstrip("\n").split("\n")
    for i in range(len(lines) - 1, 0, -1):
        t = lines[i].strip()
        if t.startswith("❯") and lines[i - 1].strip().startswith("─"):
            if t[1:].strip():
                raise Refused("draft")
            return True
    raise Refused("no_prompt")


def type_line(mac, s, text):
    """Type one line + Enter into an open session's own pane, after checking that the pane is still this
    session's, runs this Claude, is not in copy mode and shows an empty input box."""
    if not s.get("pane"):
        raise Refused("not_found")
    info = mac.tmux("display-message", "-p", "-t", s["pane"], "#{session_name}|#{pane_pid}|#{pane_in_mode}").stdout.strip().split("|")
    if len(info) != 3 or info[0] != s["tmux"] or not info[1].isdigit() or s["pid"] not in tree(mac.procs(), int(info[1])):
        raise Refused("not_found")
    if info[2] != "0":
        raise Refused("no_prompt")
    prompt_is_empty(mac.tmux("capture-pane", "-p", "-t", s["pane"]).stdout)
    r = mac.tmux("send-keys", "-t", s["pane"], "-l", "--", text)
    if r.returncode != 0:
        raise Refused("not_found")
    mac.sleep(0.3)
    mac.tmux("send-keys", "-t", s["pane"], "Enter")


def resume_when_ready(cfg, mac, sid, text, wait_s=90):
    """After a reopen: wait until the session is idle with an empty input box, then type `text`. True if sent."""
    for _ in range(int(wait_s)):
        s = next((x for x in open_sessions(cfg, mac) if x["id"] == sid), None)
        if s and s["status"] in ("idle", "agent"):
            try:
                type_line(mac, s, text)
                log(cfg, f"resume {sid[:8]}: typed {text!r}")
                return True
            except Refused:
                pass
        mac.sleep(1)
    log(cfg, f"resume {sid[:8]}: not ready in {wait_s}s, {text!r} not typed")
    return False


def rename_session(cfg, mac, sid, name, wait_s=10):
    """Open session: type `/rename <name>` into its own tmux pane (only while idle), which also renames it in the
    Claude app through Remote Control, then wait for the session file to show the new name. Closed session: change
    the saved name, used by Reopen (`--remote-control {name} -n {name}`)."""
    name = clean_name(name)
    if not LOCK.acquire(timeout=1):
        raise Refused("job_running")
    try:
        return _rename(cfg, mac, sid, name, wait_s)
    finally:
        LOCK.release()


def _rename(cfg, mac, sid, name, wait_s):
    s = {x["id"]: x for x in open_sessions(cfg, mac)}.get(sid)
    if not s:
        items = load_closed(cfg)
        for e in items:
            if e["id"] == sid:
                old, e["name"] = e.get("name"), name
                save_closed(cfg, items)
                log(cfg, f"rename closed {sid[:8]} {old!r} -> {name!r}")
                return {"name": name, "confirmed": True}
        raise Refused("not_found")
    if s["protected"]:
        raise Refused("protected")
    if s["status"] not in ("idle", "agent"):
        raise Refused("busy")
    if not s["pane"]:
        raise Refused("not_found")
    if s["name"] == name:
        return {"name": name, "confirmed": True}
    type_line(mac, s, f"/rename {name}")
    log(cfg, f"rename {sid[:8]} {s['name']!r} -> {name!r} pane={s['pane']}")
    for _ in range(int(wait_s / 0.5)):
        mac.sleep(0.5)
        now = {x["id"]: x for x in open_sessions(cfg, mac)}.get(sid)
        if now and now["name"] == name:
            return {"name": name, "confirmed": True}
    return {"name": name, "confirmed": False}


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
             "rc": bool(d.get("bridgeSessionId")), "last": (d.get("updatedAt") or d.get("startedAt") or 0) / 1000,
             "pane": tm.rsplit(".", 1)[1] if re.fullmatch(r"[^:]+:@\d+\.%\d+", tm) else "",
             "rc_url": rc_url(d.get("bridgeSessionId"))}
        s["last"] = max(s["last"], transcript_mtime(cfg, s["id"]) if s["id"] else 0)
        s["protected"] = is_protected(cfg, s)
        s["started"] = (d.get("startedAt") or 0) / 1000
        s["status_at"] = (d.get("statusUpdatedAt") or d.get("updatedAt") or 0) / 1000
        out.append(s)
    out.sort(key=lambda s: -s["last"])
    try:
        bg = background_work(cfg, mac, out)
    except Exception as e:  # noqa: BLE001 - never let this hide the list
        log(cfg, f"background check failed: {type(e).__name__}: {e}")
        bg = {}
    for s in out:
        s["bg"] = bg.get(s["id"], [])
        done = s.pop("turn_done", None)
        # Its own turn is over: idle, or "agent" while a subagent or background command still runs. A "busy" set
        # before the turn ended is stale (Claude Code can leave it while background work runs, lavish poll included).
        # "shell" is Claude Code's own word for "turn over, a background shell still runs": the background check
        # decides, so a session whose only shells are ignored listeners (lavish-axi poll) shows idle.
        if s["status"] in ("idle", "shell") or (s["status"] == "busy" and done and done >= s["status_at"]):
            s["status"] = "agent" if s["bg"] else "idle"
    return out


# ---------- background work: subagents and background commands still running ----------
#
# sessions/<pid>.json and `claude agents --json` only say busy/idle. What can be checked from outside:
# - end of turn: the session transcript gets a {"type":"system","subtype":"turn_duration"} line when a turn ends, with
#   "pendingBackgroundAgentCount" = background subagents still running (absent when none). A subagent that finishes
#   wakes the session with a task notification, which ends with a new turn_duration line, so the last one holds.
# - which subagents: <projects>/<dir>/<sessionId>/subagents/agent-<id>.jsonl. A finished one ends with an assistant message
#   whose stop_reason is "end_turn"; a running one ends on a tool call or a tool result. A subagent cannot outlive its
#   Claude process, so files older than the process start are skipped, and a "killed"/"failed" task notification in
#   the session's own transcript ends it too.
# - background command (Bash run_in_background, Monitor): its output goes to .../tasks/<id>.output, held open for
#   writing by a process under the Claude pid until the command ends. `bg_ignore` (matched against the command lines)
#   leaves out long-lived listeners such as `lavish-axi poll`.

BG_CACHE = {"t": 0, "key": None, "val": {}}
DONE_STATUS = ("completed", "failed", "killed", "stopped", "error", "cancelled")


def background_work(cfg, mac, sessions):
    key = tuple(sorted((s["id"], s["pid"]) for s in sessions)) + tuple(cfg.get("bg_ignore") or [])
    if BG_CACHE["key"] == key and mac.now() - BG_CACHE["t"] < 5:
        for s in sessions:
            s["turn_done"] = BG_CACHE.get("done", {}).get(s["id"])
        return BG_CACHE["val"]
    out = {}
    for s in sessions:
        if not s["id"]:
            continue
        agents = running_subagents(cfg, s)
        done, count = turn_end(transcript_path(cfg, s["id"]))
        s["turn_done"] = done
        if done is not None:          # Claude Code's own count wins; the files only give names
            agents = sorted(agents, key=lambda a: -a.get("_t", 0))[:count]
            agents += [{"kind": "agent", "id": "", "desc": ""} for _ in range(count - len(agents))]
        for a in agents:
            a.pop("_t", None)
        out[s["id"]] = agents
    for sid, items in background_commands(cfg, mac, sessions).items():
        out.setdefault(sid, []).extend(items)
    out = {k: v for k, v in out.items() if v}
    BG_CACHE.update(t=mac.now(), key=key, val=out, done={s["id"]: s.get("turn_done") for s in sessions})
    return out


def transcript_path(cfg, sid):
    base = os.path.join(cfg["claude_dir"], "projects")
    try:
        for d in os.listdir(base):
            p = os.path.join(base, d, f"{sid}.jsonl")
            if os.path.exists(p):
                return p
    except OSError:
        pass
    return ""


def _tail(path, n=65536):
    with open(path, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - n))
        return f.read()


def subagent_finished(path):
    """True when the subagent transcript ends with its final answer (no tool call pending)."""
    last = None
    for line in _tail(path).splitlines():
        try:
            m = json.loads(line)
        except ValueError:
            continue
        if m.get("type") in ("user", "assistant"):
            last = m
    if not last or last.get("type") != "assistant":
        return False
    msg = last.get("message") or {}
    content = msg.get("content") if isinstance(msg.get("content"), list) else []
    return msg.get("stop_reason") == "end_turn" and not any(isinstance(c, dict) and c.get("type") == "tool_use"
                                                            for c in content)


def turn_end(transcript):
    """(time the last turn ended, background agents it left running), or (None, 0) while a turn runs."""
    if not transcript:
        return None, 0
    try:
        data = _tail(transcript, 512 * 1024)
    except OSError:
        return None, 0
    last = None
    for line in data.splitlines():
        if b'"turn_duration"' not in line and not re.search(rb'"type": ?"(user|assistant)"', line):
            continue
        try:
            m = json.loads(line)
        except ValueError:
            continue
        if m.get("type") in ("user", "assistant") or m.get("subtype") == "turn_duration":
            last = m
    if not last or last.get("subtype") != "turn_duration":
        return None, 0
    return _ts(last.get("timestamp")) or 0, int(last.get("pendingBackgroundAgentCount") or 0)


def notified_done(transcript, task_id):
    """Status of the last task notification for task_id in the session transcript is a final one."""
    try:
        data = _tail(transcript, 4 * 1024 * 1024)
    except OSError:
        return False
    i = data.rfind(f"<task-id>{task_id}</task-id>".encode())
    if i < 0:
        return False
    m = re.search(rb"<status>(\w+)</status>", data[i:i + 4000])
    return bool(m and m.group(1).decode() in ("failed", "killed", "stopped", "error", "cancelled"))


def running_subagents(cfg, s):
    tp = transcript_path(cfg, s["id"])
    if not tp:
        return []
    sub = os.path.join(tp[:-6], "subagents")
    out = []
    try:
        names = os.listdir(sub)
    except OSError:
        return []
    for n in names:
        if not (n.startswith("agent-") and n.endswith(".jsonl")):
            continue
        p = os.path.join(sub, n)
        try:
            if os.path.getmtime(p) < s.get("started", 0):
                continue                     # from before this process started: cannot be running
            if subagent_finished(p):
                continue
        except OSError:
            continue
        aid = n[6:-6]
        if notified_done(tp, aid):
            continue
        meta = load_json_file(p[:-6] + ".meta.json") or {}
        out.append({"kind": "agent", "id": aid, "desc": str(meta.get("description") or meta.get("agentType") or aid)[:120],
                    "_t": os.path.getmtime(p)})
    return out


def command_desc(cmds):
    """What to show for a background command: the command Claude ran, taken from its shell wrapper
    (`zsh -c source <snapshot> && export ... && eval '<command>' < /dev/null && pwd -P ...`). Never the wrapper itself,
    which carries exported environment variables."""
    for c in cmds:
        m = re.search(r" eval '((?:[^']|'\\'')*)' < /dev/null", c)
        if m:
            return m.group(1).replace("'\\''", "'")[:160]
    for c in cmds:
        if not re.match(r"^\S*(zsh|bash|sh)( |$)", c) and " export " not in c:
            return c[:160]
    return ""


def background_commands(cfg, mac, sessions):
    procs = mac.procs()
    owner = {}                                   # pid -> session id of the Claude it runs under
    roots = {s["pid"]: s["id"] for s in sessions if s.get("pid")}
    for pid in procs:
        p, seen = pid, 0
        while p > 1 and seen < 64:
            if p in roots and p != pid:
                owner[pid] = roots[p]
                break
            p, seen = procs.get(p, (0,))[0], seen + 1
    if not owner:
        return {}
    ignore = [x.lower() for x in cfg.get("bg_ignore") or [] if x]
    out = {}
    for path, pids in mac.open_writes(set(owner)).items():
        if "/tasks/" not in path or not path.endswith(".output"):
            continue
        cmds = [procs.get(p, (0, 0, ""))[2] for p in sorted(pids)]
        if any(i in c.lower() for c in cmds for i in ignore):
            continue
        sid = owner[min(pids)]
        out.setdefault(sid, []).append({"kind": "command", "id": os.path.basename(path)[:-7], "desc": command_desc(cmds)})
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

# AppleScript gives up on an app after 120 s by default; a Mac under heavy load can take longer than that to
# answer iTerm, so the window is created under a longer limit (the osascript process gets a little more).
NEW_WINDOW_OSA = '''with timeout of 160 seconds
tell application "iTerm"
  set w to (create window with default profile)
  set s to current session of w
  {bounds}
  tell s to write text {cmd}
  return (id of w as text) & "|" & (tty of s)
end tell
end timeout'''


def parse_bounds(text):
    try:
        b = [int(float(x)) for x in text.split(",") if x.strip()]
        return b if len(b) == 4 else None
    except ValueError:
        return None


ITERM = {"down_until": 0.0}   # iTerm did not answer a moment ago: skip it for a while instead of waiting again
ITERM_DOWN_S = 90


def iterm_is_down(mac):
    return mac.now() < ITERM["down_until"]


def mark_iterm_down(cfg, mac, why):
    if not iterm_is_down(mac):
        log(cfg, f"iTerm is not answering ({why.strip()[:120]}); skipping it for {ITERM_DOWN_S}s")
    ITERM["down_until"] = mac.now() + ITERM_DOWN_S


def window_of_tty(cfg, mac, tty):
    """The iTerm window of a tty: a dict, None (iTerm answered, no such tab) or raises Refused("iterm_no_answer")."""
    if iterm_is_down(mac):
        raise Refused("iterm_no_answer")
    r = mac.osa(FIND_TTY_OSA.format(tty=as_str(tty)))
    if r.returncode != 0:
        mark_iterm_down(cfg, mac, r.stderr)
        raise Refused("iterm_no_answer")
    parts = r.stdout.strip().split("|")
    if len(parts) != 4:
        return None
    return {"window": parts[0], "bounds": parse_bounds(parts[1]), "tabs": int(parts[2]), "panes": int(parts[3])}


def close_tab(cfg, mac, tty):
    """Close the iTerm tab of a tty. True when it is gone (or never was there), False when iTerm did not answer."""
    if iterm_is_down(mac):
        return False
    r = mac.osa(CLOSE_TTY_OSA.format(tty=as_str(tty)), 20)
    if r.returncode != 0:
        mark_iterm_down(cfg, mac, r.stderr)
        return False
    return True


# Tabs this tool must close once their tmux session is gone: [{"tty", "tmux", "since"}]. A tab that could not be
# closed right away (iTerm not answering) stays here and the background sweep retries it.
def tabs_path(cfg):
    return os.path.join(cfg["state_dir"], "tabs.json")


def load_tabs(cfg):
    try:
        with open(tabs_path(cfg)) as f:
            d = json.load(f)
        return [t for t in d if isinstance(t, dict) and t.get("tty") and t.get("tmux")]
    except (OSError, ValueError, TypeError):
        return []


def save_tabs(cfg, items):
    write_json(tabs_path(cfg), items)


def note_tab(cfg, mac, tty, tmux):
    with LOCK:
        items = load_tabs(cfg)
        if any(t["tty"] == tty and t["tmux"] == tmux for t in items):
            return
        save_tabs(cfg, [t for t in items if t["tty"] != tty] + [{"tty": tty, "tmux": tmux, "since": mac.now()}])


def drop_tab(cfg, tty):
    with LOCK:
        items = load_tabs(cfg)
        if any(t["tty"] == tty for t in items):
            save_tabs(cfg, [t for t in items if t["tty"] != tty])


def window_bounds(mac, wid):
    return parse_bounds(mac.osa(f'tell application "iTerm" to get bounds of (first window whose id is {int(wid)})').stdout)


def window_exists(mac, wid):
    r = mac.osa(f'tell application "iTerm" to get id of (windows whose id is {int(wid)})')
    return r.returncode == 0 and r.stdout.strip() != ""


# ---------- close ----------

def idea_inbox(cfg):
    return os.path.expanduser(cfg.get("idea_inbox") or os.environ.get("IDEA_SHELF_INBOX")
                              or os.path.join(HOME, ".local", "share", "idea-shelf", "inbox"))


def write_idea(cfg, folder, text, source="session-park"):
    """Leave one idea for the idea-shelf plugin: one JSON file in its inbox, written under a temporary name and then
    linked to its final name, so a session never reads it half written and no file is ever written over. A session
    open in that folder puts it on its shelf, tagged [ext]. Returns the file's path."""
    if not isinstance(folder, str) or not os.path.isabs(folder) or not os.path.isdir(folder):
        raise Refused("bad_folder")
    if not isinstance(text, str):
        raise Refused("bad_text")
    text = " ".join(text.split())
    if not 1 <= len(text) <= 1000:
        raise Refused("bad_text")
    inbox = idea_inbox(cfg)
    os.makedirs(inbox, mode=0o700, exist_ok=True)
    name = f"{int(time.time() * 1000)}-{secrets.token_hex(4)}"
    tmp, final = os.path.join(inbox, f".{name}.tmp"), os.path.join(inbox, f"{name}.json")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"folder": folder, "text": text, "source": source}, f, ensure_ascii=False)
        os.link(tmp, final)   # fails if the name exists: nothing is written over
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    log(cfg, f"idea for {folder} ({len(text)} chars)")
    return final


class Refused(Exception):
    pass


_IDEAS_MOD = {}


def ideas_cli(cfg):
    """The idea-shelf plugin's idea-shelf-ideas command, loaded as a module (None when not installed)."""
    import importlib.machinery
    import importlib.util
    path = os.path.expanduser(cfg.get("idea_shelf_ideas") or "")
    if not path:
        def ver(p):
            try:
                return tuple(int(x) for x in os.path.basename(os.path.dirname(os.path.dirname(p))).split("."))
            except ValueError:
                return (0,)
        found = glob.glob(os.path.join(cfg["claude_dir"], "plugins", "cache", "*", "idea-shelf", "*", "bin",
                                       "idea-shelf-ideas"))
        path = max(found, key=ver) if found else ""
    if not path or not os.path.isfile(path):
        return None
    if path not in _IDEAS_MOD:
        loader = importlib.machinery.SourceFileLoader("idea_shelf_ideas", path)
        mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("idea_shelf_ideas", loader))
        loader.exec_module(mod)
        _IDEAS_MOD[path] = mod
    return _IDEAS_MOD[path]


def idea_store(cfg, cli):
    """The idea-shelf plugin's saved store file in this Claude config folder (a missing file: no idea saved yet)."""
    folder = os.path.join(cfg["claude_dir"], "plugins", "store")
    return cli.store_file(folder) or os.path.join(folder, "idea-shelf-none.json")


def folder_ideas(cfg, mac, folder):
    """A folder's ideas (numbered as on its shelf), the sends still waiting, and its open session, if any."""
    if not isinstance(folder, str) or not os.path.isabs(folder):
        raise Refused("bad_folder")
    cli = ideas_cli(cfg)
    if cli is None:
        raise Refused("no_idea_shelf")
    info = cli.listing(folder, idea_store(cfg, cli), idea_inbox(cfg))
    s = next((x for x in open_sessions(cfg, mac) if x["cwd"] == folder), None)
    return {"ideas": info["ideas"], "sends_waiting": info["sends_waiting"],
            "open": ({"id": s["id"], "name": s["name"], "status": s["status"]} if s else None)}


def send_idea(cfg, mac, folder, n, idea_id=None, note=""):
    """Asks the session of `folder` to send idea number n to Claude, with an optional note (idea-shelf 0.6.0+). An open
    session sends it within about 10 s; with none open, the next one that opens in the folder does."""
    if not isinstance(folder, str) or not os.path.isabs(folder) or not os.path.isdir(folder):
        raise Refused("bad_folder")
    if not isinstance(n, int) or isinstance(n, bool) or n < 1:
        raise Refused("bad_idea")
    if idea_id is not None and (not isinstance(idea_id, int) or isinstance(idea_id, bool)):
        raise Refused("bad_idea")
    if not isinstance(note, str) or len(" ".join(note.split())) > 2000:
        raise Refused("bad_note")
    cli = ideas_cli(cfg)
    if cli is None:
        raise Refused("no_idea_shelf")
    try:
        cli.send(folder, n, note, expect_id=idea_id, source="session-park", store_path=idea_store(cfg, cli),
                 inbox=idea_inbox(cfg))
    except ValueError as e:
        raise Refused("list_changed" if "changed" in str(e) else "bad_idea")
    log(cfg, f"idea {n} sent to {folder} ({len(note)} chars of note)")


def close_session(cfg, mac, sid, progress=lambda m: None, force=False, batch=None):
    """force: close it even while it works; the entry then has was_busy, and Reopen types resume_message."""
    sessions = {s["id"]: s for s in open_sessions(cfg, mac)}
    s = sessions.get(sid)
    if not s:
        raise Refused("not_found")
    if s["protected"]:
        raise Refused("protected")
    if s["status"] != "idle" and not force:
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
        note_tab(cfg, mac, tty, s["tmux"])
        try:
            win = window_of_tty(cfg, mac, tty)
        except Refused:
            # iTerm does not answer: close through tmux anyway. The tab stays in tabs.json and is closed later.
            log(cfg, f"close {sid[:8]}: iTerm did not answer; closing through tmux, tab {tty} left for the sweep")
            break
        if win:
            win["tty"] = tty
            break
    entry = {"id": sid, "name": s["name"], "cwd": s["cwd"], "tmux": s["tmux"], "rc": s["rc"],
             "bounds": win["bounds"] if win else None, "closed_at": mac.now(), "last": s["last"], "ram_mb": ram}
    if batch is not None:   # set only by Close all: "Reopen closed" brings back just the newest batch
        entry["batch"] = batch
    if s["status"] != "idle":
        entry["was_busy"], entry["was_busy_at"] = True, mac.now()
    items = [x for x in load_closed(cfg) if x["id"] != sid] + [entry]
    save_closed(cfg, items)  # saved BEFORE anything is stopped: a crash below loses nothing
    log(cfg, f"close {sid[:8]} {s['name']!r} tmux={s['tmux']} window={win and win['window']} bounds={entry['bounds']} rss={ram}MB")
    # Last check right before stopping: a reply may have started meanwhile.
    again = {x["id"]: x for x in open_sessions(cfg, mac)}.get(sid)
    if again and force and (again["status"] != "idle") != bool(entry.get("was_busy")):
        if again["status"] != "idle":      # started working since the first look
            entry["was_busy"], entry["was_busy_at"] = True, mac.now()
        else:                              # finished meanwhile: nothing to resume
            entry.pop("was_busy", None)
            entry.pop("was_busy_at", None)
        save_closed(cfg, [x for x in load_closed(cfg) if x["id"] != sid] + [entry])
    if not again or (again["status"] != "idle" and not force):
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
    for attempt in range(3):
        mac.tmux("kill-session", "-t", f"={s['tmux']}")
        if s["tmux"] not in mac.tmux("list-sessions", "-F", "#{session_name}").stdout.split():
            break
        log(cfg, f"close {sid[:8]}: tmux {s['tmux']} still there after kill-session (try {attempt + 1}); again")
        mac.sleep(1)
    tab_pending = []
    for tty in clients:
        mac.sleep(0.5)
        if close_tab(cfg, mac, tty):
            drop_tab(cfg, tty)
        else:
            tab_pending.append(tty)
            log(cfg, f"close {sid[:8]}: iTerm tab {tty} not closed (iTerm not answering); the sweep will retry")
    gone = [p for p in pids if mac.alive(p)]
    for _ in range(10):  # child processes (MCP servers) can take a few seconds to exit after the hangup
        if not gone:
            break
        mac.sleep(0.5)
        gone = [p for p in gone if mac.alive(p)]
    still = s["tmux"] in mac.tmux("list-sessions", "-F", "#{session_name}").stdout.split()
    entry["closed_at"] = mac.now()
    save_closed(cfg, [x for x in load_closed(cfg) if x["id"] != sid] + [entry])
    log(cfg, f"closed {sid[:8]}: processes left={len(gone)} tmux left={still} tabs pending={len(tab_pending)} freed~{ram}MB was_busy={bool(entry.get('was_busy'))}")
    return {"id": sid, "ram_mb": ram, "was_busy": bool(entry.get("was_busy")), "bounds": entry["bounds"], "window": win and win["window"],
            "left_processes": len(gone), "tmux_left": still, "tab_pending": tab_pending}


# ---------- reopen ----------

def detached_open(cfg, mac, e):
    """Start the conversation in a new tmux session with no window (iTerm not answering). Returns its name."""
    name = f"claude-retry-sp-{os.getpid()}-{int(mac.now() * 1000)}"
    shell = os.environ.get("SHELL") or "/bin/zsh"
    r = mac.tmux("new-session", "-d", "-s", name, "-c", e["cwd"], f"{shlex.quote(shell)} -ic {shlex.quote(reopen_cmd(cfg, e))}")
    if r.returncode != 0:
        log(cfg, f"reopen {e['id'][:8]}: tmux new-session failed: {r.stderr.strip()[:200]}")
        raise Refused("tmux_failed:" + r.stderr.strip()[:200])
    return name


def reopen_cmd(cfg, e):
    q = shlex.quote
    return cfg["reopen_cmd"].format(cwd=q(e["cwd"]), id=q(e["id"]), name=q(e.get("name") or os.path.basename(e["cwd"])))


def running_ids(cfg, mac):
    """Conversation ids with a live Claude process of any kind (terminal, desktop app, background)."""
    return {d.get("sessionId") for d in session_files(cfg) if isinstance(d.get("pid"), int) and mac.alive(d["pid"])}


def reopen_session(cfg, mac, sid, progress=lambda m: None, wait_s=150, entry=None):
    """Reopen a closed session, or (entry given) resume any conversation in a new window the same way."""
    items = load_closed(cfg)
    e = entry or next((x for x in items if x["id"] == sid), None)
    if not e:
        raise Refused("not_found")
    if any(s["id"] == sid for s in open_sessions(cfg, mac)):
        if not entry:
            save_closed(cfg, [x for x in items if x["id"] != sid])
        raise Refused("already_open")
    if entry and sid in running_ids(cfg, mac):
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
    wid, tty, detached = "", "", None
    if not iterm_is_down(mac) and mac.osa('tell application "iTerm" to count windows', 15).returncode != 0:
        mark_iterm_down(cfg, mac, "no answer to a window count")
    if not iterm_is_down(mac):
        front = mac.front_app() if cfg.get("keep_focus", True) else None
        r = mac.osa(NEW_WINDOW_OSA.format(bounds=bline, cmd=as_str(reopen_cmd(cfg, e))), 170)  # iTerm can take minutes on a loaded Mac
        # A new iTerm window brings iTerm to the front; give the focus back to the app the user (or another
        # automation) was in, so a reopen from the phone does not take keystrokes away from it.
        if front and front != ITERM_ID:
            mac.sleep(0.3)
            mac.activate(front)
        if r.returncode != 0:
            log(cfg, f"reopen {sid[:8]}: iTerm did not open the window after {round(mac.now() - t0)}s: {r.stderr.strip()[:200]}")
            mark_iterm_down(cfg, mac, r.stderr)
        else:
            wid, _, tty = r.stdout.strip().partition("|")
            log(cfg, f"reopen {sid[:8]} {e.get('name')!r} -> window {wid} {tty}")
    if not wid:
        # iTerm does not answer: start the session in a tmux session with no window, Remote Control on as always.
        # It is reachable from the phone; the sweep keeps it (a live Claude is inside).
        detached = detached_open(cfg, mac, e)
        log(cfg, f"reopen {sid[:8]} {e.get('name')!r}: iTerm not answering, started in tmux {detached} without a window")
    found = None
    deadline = mac.now() + wait_s  # real time, not a count of passes: on a loaded Mac each pass takes many seconds
    while True:
        mac.sleep(1)
        found = next((s for s in open_sessions(cfg, mac) if s["id"] == sid), None)
        if found and (found["rc"] or "--remote-control" not in cfg["reopen_cmd"]):
            break
        if mac.now() >= deadline:
            break
    got = window_bounds(mac, wid) if wid.isdigit() and not iterm_is_down(mac) else None
    if b and got and got != b:  # the window can move when the program starts; put it back once
        mac.osa(f'tell application "iTerm" to set bounds of (first window whose id is {int(wid)}) to {{{b[0]}, {b[1]}, {b[2]}, {b[3]}}}')
        got = window_bounds(mac, wid)
    if not found:
        # Undo the window we opened, so a late start cannot leave a second Claude on the same conversation
        # when the user presses Reopen again: kill the tmux session attached to its tab, then close the tab.
        if detached:
            mac.tmux("kill-session", "-t", f"={detached}")
        for l in mac.tmux("list-clients", "-F", "#{client_tty}|#{session_name}").stdout.splitlines():
            ctty, _, tsess = l.partition("|")
            if tty and ctty == tty and tsess:
                mac.tmux("kill-session", "-t", f"={tsess}")
        mac.sleep(1)
        if tty and not close_tab(cfg, mac, tty):
            note_tab(cfg, mac, tty, "gone-after-failed-reopen")
        log(cfg, f"reopen {sid[:8]}: no live session with this id after {wait_s}s; window closed, kept in the closed list")
        raise Refused("did_not_start")
    save_closed(cfg, [x for x in load_closed(cfg) if x["id"] != sid])
    if tty:
        note_tab(cfg, mac, tty, found["tmux"])
    secs = round(mac.now() - t0)
    log(cfg, f"reopened {sid[:8]} in {secs}s rc={found['rc']} bounds saved={b} now={got} "
             f"{'tmux ' + detached + ' (no window)' if detached else 'window ' + wid}")
    resumed = None
    if e.get("was_busy") and cfg.get("resume_message"):
        progress("resuming")
        resumed = resume_when_ready(cfg, mac, sid, cfg["resume_message"])
    return {"id": sid, "window": wid or None, "detached": detached, "bounds_saved": b, "bounds_now": got, "rc": found["rc"], "seconds": secs,
            "pid": found["pid"], "tmux": found["tmux"], "resumed": resumed}


# ---------- sweep: tmux sessions with no Claude, tabs with no tmux ----------

SHELLS = {"zsh", "bash", "sh", "fish", "login", "dash"}
SWEEP_EMPTY_S = 120     # a tmux session must look empty for this long (Claude may be between two auto-retry launches)
TAB_MAX_AGE_S = 86400


def claude_inside(procs, root):
    """A Claude (or its auto-retry launcher) anywhere under the pane process, not only a direct child."""
    return any("claude" in procs[p][2] for p in tree(procs, root))


def sweep(cfg, mac, seen):
    """Close what was left behind. `seen` ({tmux name: time first seen empty}) lives between calls.
    1. a tmux session `claude-retry-*` with no Claude under any of its panes (every descendant is looked at) and no
       live session file, empty for SWEEP_EMPTY_S: killed. Never one with a Claude alive.
    2. an iTerm tab this tool knows (tabs.json, or a client of a claude-retry-* tmux) whose tmux session is gone and
       whose terminal has only an idle shell left: closed. Tabs of other things are never touched."""
    if not LOCK.acquire(blocking=False):
        return
    try:
        now = mac.now()
        live = [n for n in mac.tmux("list-sessions", "-F", "#{session_name}").stdout.split()]
        retry = [n for n in live if n.startswith("claude-retry-")]
        for l in mac.tmux("list-clients", "-a", "-F", "#{client_tty}|#{session_name}").stdout.splitlines():
            ctty, _, tsess = l.partition("|")
            if ctty and tsess.startswith("claude-retry-"):
                note_tab(cfg, mac, ctty, tsess)
        if retry:
            procs = mac.procs()
            roots = {}
            for l in mac.tmux("list-panes", "-a", "-F", "#{session_name}|#{pane_pid}").stdout.splitlines():
                n, _, pid = l.partition("|")
                if pid.isdigit():
                    roots.setdefault(n, []).append(int(pid))
            owned = {(d.get("tmux") or "").split(":", 1)[0] for d in session_files(cfg)
                     if isinstance(d.get("pid"), int) and mac.alive(d["pid"])}
            for n in retry:
                if n in owned or any(claude_inside(procs, r) for r in roots.get(n, [])):
                    seen.pop(n, None)
                    continue
                first = seen.setdefault(n, now)
                if now - first >= SWEEP_EMPTY_S:
                    mac.tmux("kill-session", "-t", f"={n}")
                    seen.pop(n, None)
                    gone = n not in mac.tmux("list-sessions", "-F", "#{session_name}").stdout.split()
                    log(cfg, f"sweep: tmux {n} had no Claude for {round(now - first)}s; killed={gone}")
                    if gone:
                        live.remove(n)
        for n in list(seen):
            if n not in live:
                seen.pop(n, None)
        for t in load_tabs(cfg):
            if t["tmux"] in live:
                continue
            if now - float(t.get("since") or now) > TAB_MAX_AGE_S:
                drop_tab(cfg, t["tty"])
                log(cfg, f"sweep: tab {t['tty']} (tmux {t['tmux']}) dropped after {TAB_MAX_AGE_S // 3600} h")
                continue
            left = [c for c in mac.tty_procs(t["tty"]) if c not in SHELLS]
            if left:
                continue                     # something still runs in it: not ours to close
            if close_tab(cfg, mac, t["tty"]):
                drop_tab(cfg, t["tty"])
                log(cfg, f"sweep: iTerm tab {t['tty']} closed (its tmux {t['tmux']} is gone)")
    finally:
        LOCK.release()


def sweep_loop(cfg, mac, every=60):
    seen = {}
    while True:
        time.sleep(every)       # real time: a fake Mac's sleep returns at once
        try:
            sweep(cfg, mac, seen)
        except Exception as e:  # noqa: BLE001 - a failed sweep must never take the server down
            log(cfg, f"sweep failed: {type(e).__name__}: {e}")


# ---------- all at once ----------

def busy_open(cfg, mac):
    """Open sessions that Close all would stop in the middle of work."""
    return [{"id": s["id"], "name": s["name"], "status": s["status"], "bg": s["bg"]} for s in open_sessions(cfg, mac)
            if not s["protected"] and s["status"] != "idle"]


def close_all(cfg, mac, mode, ids, busy_ids=(), progress=lambda m: None):
    """Close the sessions the user saw (`ids`), unprotected and still open. mode "idle": only the idle ones.
    Only ids in `busy_ids` (shown to the user as working) may be stopped while working; any other one that started
    working since is refused. Stops at the first iterm_no_answer, and when the page asks to stop."""
    ids, busy_ids = set(ids), set(busy_ids)
    todo = [s for s in open_sessions(cfg, mac) if s["id"] in ids and not s["protected"]
            and (mode == "all" or s["status"] == "idle")]
    done, failed = [], []
    batch = mac.now()
    for i, s in enumerate(todo, 1):
        if progress(f"{i}/{len(todo)} {s['name']}"):
            failed += [{"id": x["id"], "name": x["name"], "error": "stopped"} for x in todo[i - 1:]]
            break
        try:
            r = close_session(cfg, mac, s["id"], force=(mode == "all" and s["id"] in busy_ids), batch=batch)
            done.append({"id": s["id"], "name": s["name"], "ram_mb": r["ram_mb"], "was_busy": r["was_busy"]})
        except Exception as e:  # noqa: BLE001 - one failure must not skip the rest
            failed.append({"id": s["id"], "name": s["name"], "error": str(e) if isinstance(e, Refused) else f"{type(e).__name__}: {e}"[:200]})
            if str(e) == "iterm_no_answer":
                break
    log(cfg, f"close all ({mode}): closed {len(done)}, failed {len(failed)}")
    return {"closed": done, "failed": failed, "ram_mb": sum(d["ram_mb"] or 0 for d in done)}


def last_batch(closed):
    """The closed entries stamped by the most recent Close all run (newest batch present); none without a batch."""
    batches = [c["batch"] for c in closed if c.get("batch") is not None]
    return [c for c in closed if c.get("batch") == max(batches)] if batches else []


def reopen_all(cfg, mac, progress=lambda m: None):
    """Reopen the sessions the most recent Close all closed, oldest close first; a failure is reported and the next
    one goes on. Sessions closed one by one, or by an older Close all, stay closed."""
    todo = sorted(last_batch(load_closed(cfg)), key=lambda x: x.get("closed_at", 0))
    if not todo:
        return {"reopened": [], "failed": [], "message": "nothing_from_close_all"}
    done, failed = [], []
    for i, e in enumerate(todo, 1):
        name = e.get("name") or os.path.basename(e.get("cwd") or "")
        if progress(f"{i}/{len(todo)} {name}"):
            failed += [{"id": x["id"], "name": x.get("name"), "error": "stopped"} for x in todo[i - 1:]]
            break
        try:
            r = reopen_session(cfg, mac, e["id"])
            done.append({"id": e["id"], "name": name, "resumed": r["resumed"]})
        except Exception as ex:  # noqa: BLE001
            failed.append({"id": e["id"], "name": name, "error": str(ex) if isinstance(ex, Refused) else f"{type(ex).__name__}: {ex}"[:200]})
    log(cfg, f"reopen all: reopened {len(done)}, failed {len(failed)}")
    return {"reopened": done, "failed": failed}


def forget(cfg, sid):
    if not LOCK.acquire(timeout=1):
        raise Refused("job_running")
    try:
        return _forget(cfg, sid)
    finally:
        LOCK.release()


def _forget(cfg, sid):
    items = load_closed(cfg)
    if not any(x["id"] == sid for x in items):
        raise Refused("not_found")
    save_closed(cfg, [x for x in items if x["id"] != sid])
    log(cfg, f"forgot {sid[:8]}")


def seen_path(cfg):
    return os.path.join(cfg["state_dir"], "seen.json")


def ended_entry(cfg, sid, name, cwd, last, tmux="", rc=True):
    """A closed-list entry for a session that ended without this tool (kill, crash, Mac restart)."""
    return {"id": sid, "name": name, "cwd": cwd, "tmux": tmux, "rc": rc, "bounds": None,
            "closed_at": max(last or 0, transcript_mtime(cfg, sid)), "last": last, "ram_mb": None, "ended": "outside"}


def note_ended(cfg, mac, opened):
    """Sessions this page saw open that are gone, and were not closed here, join the closed list (no duplicates).

    seen.json keeps the open sessions of the last look, so a session killed from a shell, one that crashed and all of
    them after a Mac restart show up as closed with Reopen. Not added: an id already in the closed list, an id still
    running anywhere (desktop app, background), and an id whose process is still alive (a /clear goes on under a new
    id in the same process)."""
    with SEEN_LOCK:
        seen = load_json_file(seen_path(cfg))
        seen = seen if isinstance(seen, dict) else {}
        now_ids = {s["id"] for s in opened if s.get("id")}
        gone = [v for k, v in seen.items() if k not in now_ids and isinstance(v, dict)]
        if gone:
            have = {c["id"] for c in load_closed(cfg)}
            running = running_ids(cfg, mac)
            add = []
            for g in gone:
                pid = g.get("pid")
                if g["id"] in have or g["id"] in running or (isinstance(pid, int) and mac.alive(pid)):
                    continue
                if not g.get("cwd"):
                    continue
                add.append(ended_entry(cfg, g["id"], g.get("name") or os.path.basename(g["cwd"]), g["cwd"], g.get("last"),
                                       g.get("tmux") or "", bool(g.get("rc"))))
                log(cfg, f"ended outside {g['id'][:8]} {g.get('name')!r}: added to the closed list")
            if add:
                have = {c["id"] for c in load_closed(cfg)}  # read again right before the write
                save_closed(cfg, load_closed(cfg) + [a for a in add if a["id"] not in have])
        new = {s["id"]: {k: s.get(k) for k in ("id", "pid", "name", "cwd", "tmux", "rc", "last")}
               for s in opened if s.get("id")}
        if new != seen:
            write_json(seen_path(cfg), new)


def adopt(cfg, mac, sid):
    """Puts one conversation that ended outside this tool in the closed list, by id (from the All index)."""
    if any(c["id"] == sid for c in load_closed(cfg)):
        raise Refused("already_closed")
    if sid in running_ids(cfg, mac) or any(s["id"] == sid for s in open_sessions(cfg, mac)):
        raise Refused("already_open")
    idx = AllIndex(cfg)
    idx.refresh()
    r = next((v for k, v in idx.rows.items() if os.path.basename(k)[:-6] == sid), None)
    if not r or not r.get("cwd"):
        raise Refused("not_found")
    raw = r.get("title") or r.get("agent") or os.path.basename(r["cwd"]) or "session"
    try:
        name = clean_name(raw.lstrip("-")[:60])
    except Refused:
        name = os.path.basename(r["cwd"]) or "session"
    e = ended_entry(cfg, sid, name, r["cwd"], transcript_mtime(cfg, sid))
    save_closed(cfg, [x for x in load_closed(cfg) if x["id"] != sid] + [e])
    log(cfg, f"adopted {sid[:8]} {name!r} into the closed list")
    return e


def state(cfg, mac, show_hidden=True):
    """The three lists. show_hidden=False leaves out test-folder and subsession entries and counts them in "hidden";
    True keeps them, each marked with "hide" (the reason)."""
    opened = open_sessions(cfg, mac)
    try:
        note_ended(cfg, mac, opened)
    except Exception as e:  # noqa: BLE001 - never let this hide the list
        log(cfg, f"ended-outside check failed: {type(e).__name__}: {e}")
    ids = {s["id"] for s in opened}
    closed = []
    for e in sorted(load_closed(cfg), key=lambda x: -x.get("closed_at", 0)):
        if e["id"] in ids:  # reopened by other means: it is open again
            continue
        c = dict(e)
        c["last"] = max(e.get("last") or 0, transcript_mtime(cfg, e["id"]))
        closed.append(c)
    now = mac.now()
    limit = float(cfg.get("suggest_idle_min") or DEFAULTS["suggest_idle_min"]) * 60
    # never a busy, protected or unknown-status session; app (non-tmux) sessions are not in `opened` at all
    suggest = [{"id": s["id"], "name": s["name"], "cwd": s["cwd"], "last": s["last"], "idle_s": int(now - s["last"]),
                "rc_url": s["rc_url"]}
               for s in opened if s["status"] == "idle" and not s["protected"] and s["last"] and now - s["last"] >= limit]
    suggest.sort(key=lambda s: -s["idle_s"])
    out = {"suggest": suggest,
           "open": [{k: s[k] for k in ("id", "name", "cwd", "status", "rc", "rc_url", "last", "protected", "bg")} for s in opened],
           "closed": [{k: c.get(k) for k in ("id", "name", "cwd", "closed_at", "last", "ram_mb", "was_busy", "batch", "ended")} for c in closed]}
    reasons = {}
    for k in ("suggest", "open", "closed"):
        for x in out[k]:
            if x["id"] not in reasons:
                reasons[x["id"]] = hide_reason(cfg, x.get("cwd"), x["id"])
    hidden = {k: 0 for k in out}
    for k in out:
        keep = []
        for x in out[k]:
            why = reasons[x["id"]]
            if why:
                hidden[k] += 1
                if show_hidden:
                    x["hide"] = why
                    keep.append(x)
            else:
                keep.append(x)
        out[k] = keep
    hidden["total"] = len({i for i, w in reasons.items() if w})
    return {"settings": {k: cfg.get(k) for k in SETTINGS}, "suggest": out["suggest"], "open": out["open"],
            "closed": out["closed"], "hidden": hidden, "last_batch": len(last_batch(closed))}


# ---------- Mac load (CPU, memory, swap) ----------
# Read from the JSON-lines log that carga-vigia (mac-remote plugin, >= 0.6.0) appends every 60 s. Older lines
# have no cpu_pct / mem_pressure: those points are null and the chart shows a gap, never an estimate.

RANGES = {"1h": (3600, 60), "24h": (86400, 300), "7d": (7 * 86400, 1800)}  # window s, bucket s


def _num(x):
    return x if isinstance(x, (int, float)) and not isinstance(x, bool) else None


class LoadLog:
    """Keeps the log's measurements in memory, reading only what was appended since the last call."""

    def __init__(self, path):
        self.path = path
        self.rows = []      # (ts, cpu %, pressure %, pressure level, swap MB, used MB, load1)
        self.last = None    # last full measurement (dict)
        self.pos = 0
        self.ino = None
        self.mtime = None
        self.head = None
        self.lock = threading.Lock()

    def refresh(self):
        try:
            st = os.stat(self.path)
        except OSError:
            return False
        # rotated or pruned (new inode, shorter, or rewritten with no growth): read again from the top
        head = b""
        try:
            with open(self.path, "rb") as f:
                head = f.read(64)
        except OSError:
            pass
        if (st.st_ino != self.ino or st.st_size < self.pos or head != self.head
                or (st.st_size == self.pos and st.st_mtime_ns != self.mtime)):
            self.rows, self.pos, self.ino, self.last = [], 0, st.st_ino, None
        self.mtime, self.head = st.st_mtime_ns, head
        if st.st_size == self.pos:
            return True
        with open(self.path, "rb") as f:
            f.seek(self.pos)
            data = f.read()
        end = data.rfind(b"\n") + 1          # leave a half-written last line for next time
        self.pos += end
        for line in data[:end].splitlines():
            try:
                m = json.loads(line)
                ts = int(m["ts"])
                fp = _num(m.get("mem_free_pct"))
                row = (ts, _num(m.get("cpu_pct")), None if fp is None else 100 - fp, _num(m.get("mem_pressure")),
                       _num(m.get("swap_used_mb")), _num(m.get("mem_used_mb")), _load1(m))
            except (ValueError, KeyError, TypeError, OverflowError, AttributeError):
                continue
            self.rows.append(row)
            self.last = m
        cut = time.time() - 8 * 86400
        if self.rows and self.rows[0][0] < cut:
            self.rows = [r for r in self.rows if r[0] >= cut]
        return True

    def series(self, rng, now=None):
        with self.lock:
            ok = self.refresh()
            rows, last = list(self.rows), self.last
        if not ok:
            return {"available": False}
        span, step = RANGES.get(rng, RANGES["1h"])
        now = now or time.time()
        return {"available": True, "range": rng if rng in RANGES else "1h", "step": step, "from": int(now - span),
                "to": int(now), "points": downsample([r for r in rows if r[0] >= now - span], step),
                "now": current(last)}


def downsample(rows, step):
    """Bucket rows by `step` seconds: [ts, cpu avg, cpu max, pressure % avg, pressure level max, swap MB avg,
    used MB avg, load1 avg]. A field with no value in the bucket is null."""
    buckets = {}
    for r in rows:
        buckets.setdefault(r[0] - r[0] % step, []).append(r)
    out = []
    for b in sorted(buckets):
        rs = buckets[b]

        def col(i):
            return [r[i] for r in rs if r[i] is not None]

        def avg(i, nd=1):
            v = col(i)
            return round(sum(v) / len(v), nd) if v else None
        cpu, lvl = col(1), col(3)
        ts = rs[-1][0] if step <= 60 else b + step // 2
        out.append([ts, avg(1), max(cpu) if cpu else None, avg(2), max(lvl) if lvl else None, avg(4, 0), avg(5, 0),
                    avg(6, 2)])
    return out


def _load1(m):
    load = m.get("load")
    return _num(load[0]) if isinstance(load, list) and load else None


def current(m):
    """The latest measurement for the big numbers, and apps now (memory and CPU lists merged per app)."""
    if not m:
        return None
    apps = {}
    tops = [m.get("mem_top"), m.get("cpu_top")]
    for a in [a for t in tops if isinstance(t, list) for a in t]:
        if isinstance(a, dict) and a.get("app"):
            apps[str(a["app"])] = {"app": str(a["app"]), "mb": _num(a.get("mb")) or 0, "cpu": _num(a.get("cpu")) or 0,
                                   "n": _num(a.get("n")) or 0}
    keys = ("ts", "cpu_pct", "mem_used_mb", "mem_total_mb", "mem_app_mb", "mem_wired_mb", "mem_compressed_mb",
            "mem_free_pct", "mem_pressure", "swap_used_mb", "swap_total_mb")
    out = {k: _num(m.get(k)) for k in keys}
    out["load1"] = _load1(m)
    out["apps"] = sorted(apps.values(), key=lambda a: -a["mb"])
    return out


# ---------- "All" tab: every conversation under one folder ----------

AGENDA_NAME = re.compile(r"^claude-[\w.-]+-\d{1,2}-\d{1,2}-\d+$")
HEAD = TAIL = 256 * 1024
INDEX_V = 2


def project_dir_name(path):
    """Claude Code's folder name for a project path (every character other than a letter or digit becomes -)."""
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def human_text(m, strict=True):
    """The text of a prompt the person typed, or "" (tool results, meta lines, command wrappers). strict: also
    "" for a prompt an SDK caller sent (turnOrigin "sdk" with no human origin), as in `claude -p` runs."""
    if m.get("type") != "user" or m.get("isMeta") or m.get("isSidechain"):
        return ""
    if strict and m.get("turnOrigin") == "sdk" and not m.get("origin"):
        return ""
    c = (m.get("message") or {}).get("content")
    if isinstance(c, list):
        if any(isinstance(x, dict) and x.get("type") == "tool_result" for x in c):
            return ""
        c = " ".join(x.get("text", "") for x in c if isinstance(x, dict) and x.get("type") == "text")
    if not isinstance(c, str):
        return ""
    t = c.strip()
    if not t or t.startswith(("<local-command", "<command-", "<system-reminder", "<bash-", "Caveat:", "<task-notification")):
        return ""
    return t


def _lines(data):
    for line in data.split(b"\n"):
        if line.startswith(b"{"):
            try:
                yield json.loads(line)
            except ValueError:
                continue


def count_prompts(data):
    """Prompts typed by a person in a chunk of transcript lines (bytes test first, JSON only for candidates)."""
    n = 0
    for line in data.split(b"\n"):
        if (b'"type":"user"' in line or b'"type": "user"' in line) and b'"tool_use_id"' not in line \
                and b'"isMeta":true' not in line:
            try:
                if human_text(json.loads(line)):
                    n += 1
            except ValueError:
                pass
    return n


def index_file(path, old=None):
    """One transcript -> its index row. `old` (same file, smaller) lets it read only the appended part."""
    st = os.stat(path)
    row = {"size": st.st_size, "mtime": st.st_mtime}
    with open(path, "rb") as f:
        head = f.read(HEAD)
        if st.st_size > HEAD + TAIL:
            f.seek(st.st_size - TAIL)
            tail = f.read()
        else:
            tail = head + f.read()
        cwd = entry = first = ""
        typed = []
        side = False
        for m in _lines(head[:head.rfind(b"\n") + 1]):
            cwd = cwd or m.get("cwd") or ""
            entry = entry or m.get("entrypoint") or ""
            side = side or bool(m.get("isSidechain"))
            first = first or human_text(m, strict=False)
            t = human_text(m)
            if t and len(typed) < 3:
                typed.append(t[:200])
            if cwd and entry and first and len(typed) >= 3:
                break
        title = agent = ""
        last_ts = ""
        for m in _lines(tail[tail.find(b"\n") + 1:] if st.st_size > HEAD + TAIL else tail):
            if m.get("type") == "custom-title" and m.get("customTitle"):
                title = str(m["customTitle"])
            elif m.get("type") == "agent-name" and m.get("agentName"):
                agent = str(m["agentName"])
            if isinstance(m.get("timestamp"), str):
                last_ts = m["timestamp"]
        # prompts: count only what was appended since the last index of this file
        start, prompts = (old["offset"], old["prompts"]) if old and old.get("offset", 0) <= st.st_size else (0, 0)
        f.seek(start)
        while True:
            chunk = f.read(4 * 1024 * 1024)
            if not chunk:
                break
            cut = chunk.rfind(b"\n") + 1
            if cut == 0 and len(chunk) < 4 * 1024 * 1024:
                break
            if cut == 0:
                cut = len(chunk)
            prompts += count_prompts(chunk[:cut])
            start += cut
            f.seek(start)
    row.update(opener=head_opener(path), cwd=cwd, entrypoint=entry, sidechain=side, first=first[:300], typed=typed, title=title, agent=agent,
               last=last_ts, prompts=prompts, offset=start, repl=head_repl(path))
    return row


def cwd_hidden(cwd, patterns):
    """True when `cwd` is under a "/path" pattern or has a path segment matching a name pattern."""
    cwd = (cwd or "").rstrip("/")
    segs = [x for x in cwd.split("/") if x]
    for pat in patterns or []:
        if not isinstance(pat, str) or not pat.strip():
            continue
        pat = pat.strip().rstrip("/")
        if pat.startswith("/"):
            if cwd == pat or cwd.startswith(pat + "/"):
                return True
        elif any(fnmatch.fnmatchcase(x, pat) for x in segs):
            return True
    return False


def opener_text(m):
    """The first message of a conversation as one line: "/name args" for a slash command, else the typed text.
    "" for lines that are not a person's or a command's message."""
    if m.get("type") != "user" or m.get("isMeta") or m.get("isSidechain"):
        return ""
    c = (m.get("message") or {}).get("content")
    if isinstance(c, list):
        if any(isinstance(x, dict) and x.get("type") == "tool_result" for x in c):
            return ""
        c = " ".join(x.get("text", "") for x in c if isinstance(x, dict) and x.get("type") == "text")
    if not isinstance(c, str):
        return ""
    t = c.strip()
    cmd = re.search(r"<command-name>\s*(.*?)\s*</command-name>", t, re.S)
    if cmd:
        args = re.search(r"<command-args>(.*?)</command-args>", t, re.S)
        return " ".join((cmd.group(1) + " " + (args.group(1) if args else "")).split())[:200]
    if not t or t.startswith(("<local-command", "<system-reminder", "<bash-", "Caveat:", "<task-notification")):
        return ""
    return " ".join(t.split())[:200]


def head_opener(path):
    """The opener (see opener_text) of the transcript at `path`, read from its first bytes ("" if none)."""
    try:
        with open(path, "rb") as f:
            head = f.read(HEAD)
    except OSError:
        return ""
    for m in _lines(head[:head.rfind(b"\n") + 1]):
        t = opener_text(m)
        if t:
            return t
    return ""


def opener_hidden(opener, patterns):
    return any(isinstance(pre, str) and pre.strip() and opener.startswith(pre.strip()) for pre in patterns or [])


OPENER_CACHE = {}


def session_opener(cfg, sid):
    """Opener of session `sid`, read once (a missing transcript is not cached)."""
    if sid in OPENER_CACHE:
        return OPENER_CACHE[sid]
    p = transcript_path(cfg, sid) if sid else None
    if not p:
        return ""
    OPENER_CACHE[sid] = head_opener(p)
    return OPENER_CACHE[sid]


def head_repl(path):
    """True when the transcript starts with Code Mode's "repl-mode" entry, which a subsession (claude-sub) writes."""
    try:
        with open(path, "rb") as f:
            head = f.read(HEAD)
    except OSError:
        return False
    for line in head.split(b"\n"):
        if b'"repl-mode"' in line:
            try:
                m = json.loads(line)
            except ValueError:
                continue
            if m.get("type") == "repl-mode" and m.get("replMode") is True:
                return True
    return False


REPL_CACHE = {}


def is_subsession(cfg, sid):
    """Whether session `sid` is a subsession, read once from its transcript (a missing transcript is not cached)."""
    if sid in REPL_CACHE:
        return REPL_CACHE[sid]
    p = transcript_path(cfg, sid) if sid else None
    if not p:
        return False
    REPL_CACHE[sid] = head_repl(p)
    return REPL_CACHE[sid]


def hide_reason(cfg, cwd, sid):
    """Why a session is hidden by default ("test folder", "subsession") or "" for a normal one."""
    if cwd_hidden(cwd, cfg.get("hide_cwd")):
        return "test folder"
    if cfg.get("hide_subsessions", True) and is_subsession(cfg, sid):
        return "subsession"
    if cfg.get("hide_first_prompts") and opener_hidden(session_opener(cfg, sid), cfg.get("hide_first_prompts")):
        return "robot"
    return ""


def robot_reason(r, cfg=None):
    """Why a conversation looks like a robot's, or "" for a person's."""
    if r.get("entrypoint", "").startswith("sdk"):
        return "headless (" + r["entrypoint"] + ")"
    t0 = (r.get("typed") or [""])[0]
    for pre in (cfg or {}).get("robot_prompts") or []:
        if pre and t0.startswith(pre):
            return "robot prompt"
    for name in (r.get("title"), r.get("agent")):
        if name and AGENDA_NAME.match(name):
            return "scheduled (" + name + ")"
    if r.get("sidechain"):
        return "subagent"
    if (cfg or {}).get("hide_first_prompts") and opener_hidden(r.get("opener") or "", cfg["hide_first_prompts"]):
        return "robot"
    if cwd_hidden(r.get("cwd"), (cfg or {}).get("hide_cwd")):
        return "test folder"
    if (cfg or {}).get("hide_subsessions", True) and r.get("repl"):
        return "subsession"
    if r.get("prompts", 0) == 0:
        return "no prompt typed"
    return ""


def _ts(iso):
    try:
        return time.mktime(time.strptime(iso[:19], "%Y-%m-%dT%H:%M:%S")) - time.timezone
    except (ValueError, TypeError):
        return 0


class AllIndex:
    """Index of every transcript under all_root, kept in state_dir/all-index.json (keyed by path, size and mtime).
    A background thread refreshes it; requests read what is there."""

    def __init__(self, cfg):
        self.cfg = cfg
        root = os.path.expanduser(cfg.get("all_root") or HOME)
        self.root = root.rstrip("/")
        self.prefix = project_dir_name(self.root)
        self.path = os.path.join(cfg["state_dir"], "all-index.json")
        saved = load_json_file(self.path) or {}
        self.rows = saved.get("rows", {}) if saved.get("v") == INDEX_V else {}
        self.lock = threading.Lock()
        self.progress = {"done": 0, "total": 0, "running": False}
        self.scanned = 0

    def files(self):
        base = os.path.join(self.cfg["claude_dir"], "projects")
        out = []
        try:
            dirs = [d for d in os.listdir(base) if d == self.prefix or d.startswith(self.prefix + "-")]
        except OSError:
            return out
        for d in dirs:
            try:
                for n in os.listdir(os.path.join(base, d)):
                    if n.endswith(".jsonl") and re.fullmatch(r"[0-9a-f-]{36}\.jsonl", n):
                        out.append(os.path.join(base, d, n))
            except OSError:
                continue
        return out

    def refresh(self, nice=True):
        """Index new and changed files (a no-op when nothing changed)."""
        with self.lock:
            if self.progress["running"]:
                return
            self.progress["running"] = True
        try:
            if nice:
                try:
                    os.nice(0)
                except OSError:
                    pass
            files = self.files()
            todo = []
            for f in files:
                try:
                    st = os.stat(f)
                except OSError:
                    continue
                r = self.rows.get(f)
                if not r or r["size"] != st.st_size or r["mtime"] != st.st_mtime:
                    todo.append(f)
            self.progress.update(done=0, total=len(todo))
            dirty = 0
            for f in todo:
                old = self.rows.get(f)
                try:
                    self.rows[f] = index_file(f, old if old and old["size"] <= os.path.getsize(f) else None)
                except OSError:
                    pass
                self.progress["done"] += 1
                dirty += 1
                if dirty >= 200:
                    self.save()
                    dirty = 0
            for f in [f for f in self.rows if f not in set(files)]:
                del self.rows[f]
            if todo:
                self.save()
            self.scanned = time.time()
        finally:
            self.progress["running"] = False

    def refresh_soon(self):
        if not self.progress["running"] and time.time() - self.scanned > 30:
            threading.Thread(target=self.refresh, daemon=True).start()

    def save(self):
        os.makedirs(self.cfg["state_dir"], exist_ok=True)
        with LOCK:
            write_json(self.path, {"v": INDEX_V, "rows": dict(self.rows)})

    def query(self, q="", folder=None, robots=False, offset=0, limit=50, open_ids=None, running=None):
        items, folders, hidden = self._items(q, folder, robots, open_ids, running)
        return {"total": len(items), "hidden_robots": hidden, "items": items[offset:offset + limit],
                "folders": sorted(folders.items()), "indexing": dict(self.progress), "root": self.root}

    def groups(self, q="", robots=False, open_ids=None, running=None):
        """One row per folder, most recent first: how many conversations match and the newest one."""
        items, _, hidden = self._items(q, None, robots, open_ids, running)
        out = {}
        for it in items:                  # newest first, so the first seen is the folder's newest
            g = out.get(it["folder"])
            if g is None:
                out[it["folder"]] = {"folder": it["folder"], "count": 1, "last": it["last"], "newest": it,
                                     "open": int(it["open"])}
            else:
                g["count"] += 1
                g["open"] += int(it["open"])
        return {"total": len(items), "hidden_robots": hidden, "groups": list(out.values()),
                "indexing": dict(self.progress), "root": self.root}

    def _items(self, q, folder, robots, open_ids, running):
        open_ids, running = open_ids or {}, running or set()
        items, folders, hidden = [], {}, 0
        ql = q.lower().strip()
        for path, r in list(self.rows.items()):
            sid = os.path.basename(path)[:-6]
            rel = os.path.relpath(r["cwd"], self.root) if r.get("cwd", "").startswith(self.root) else (r.get("cwd") or "?")
            rel = "" if rel == "." else rel
            folders[rel] = folders.get(rel, 0) + 1
            if "repl" not in r:        # rows indexed before 0.13.0: read once from the transcript head
                r["repl"] = head_repl(path)
            if "opener" not in r:      # rows indexed before 0.15.0
                r["opener"] = head_opener(path)
            robot = robot_reason(r, self.cfg)
            if robot and not robots:
                hidden += 1
                continue
            if folder is not None and rel != folder:   # "" is the top folder itself
                continue
            title = r.get("title") or r.get("agent") or title_from_prompts(r, self.cfg)
            if ql and ql not in (title + " " + rel + " " + (r.get("first") or "")).lower():
                continue
            items.append({"id": sid, "title": title[:120], "folder": rel, "cwd": r.get("cwd"), "prompts": r.get("prompts", 0),
                          "last": _ts(r.get("last")) or r.get("mtime"), "robot": robot,
                          "open": sid in open_ids, "rc_url": open_ids.get(sid, ""), "running": sid in running})
        items.sort(key=lambda x: -(x["last"] or 0))
        return items, folders, hidden


def title_from_prompts(r, cfg):
    auto = [a for a in cfg.get("auto_prompts") or [] if a]
    for t in r.get("typed") or []:
        if not any(t.startswith(a) for a in auto):
            return " ".join(t.split())
    return " ".join((r.get("first") or "").split())


def load_json_file(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def resume_any(cfg, mac, idx, sid, progress=lambda m: None):
    """Open any indexed conversation in a new terminal window (same way as Reopen)."""
    r = next((v for k, v in idx.rows.items() if os.path.basename(k)[:-6] == sid), None)
    if not r or not r.get("cwd"):
        raise Refused("not_found")
    raw = r.get("title") or r.get("agent") or os.path.basename(r["cwd"]) or "session"
    try:
        name = clean_name(raw.lstrip("-")[:60])
    except Refused:
        name = os.path.basename(r["cwd"]) or "session"
    return reopen_session(cfg, mac, sid, progress, entry={"id": sid, "name": name, "cwd": r["cwd"], "bounds": None})


# ---------- check and update Claude Code ----------

CLASSIFY_PROMPT = """You sort a Claude Code changelog report for the person who runs this Mac. Below is the report of the
update-check script: LOCAL HITS (changelog lines with where this machine uses the thing), WEAK (topic only, no file
evidence) and OTHER LINES (no local match). Rules:
- may_break: the line changes, removes, tightens or renames something the evidence shows is used. Say the file or
  setting and what changes. Unsure ones go here too, starting with "unsure:".
- improves: a fix or addition for something this person uses, nothing to adapt.
- news: from OTHER LINES, what this person would notice or use (terminal and background sessions, subagents, Remote
  Control, skills, plugins, mods, /loop, Code Mode, memory or speed, visible changes). One short plain line each.
- not_affect: how many lines are left (a number, no list).
- verdict: one sentence: safe to update, safe with one adjustment, or risky and why.
Write every text in {lang}. Answer with ONLY one JSON object:
{{"verdict": "...", "may_break": ["..."], "improves": ["..."], "news": ["..."], "not_affect": 0}}

REPORT:
{report}"""


def _vt(v):
    return tuple(int(x) for x in re.findall(r"\d+", v or "")[:3])


def find_update_check(cfg):
    """The update-check script: the configured path, or the newest version in the plugin cache."""
    if cfg.get("update_check"):
        return os.path.expanduser(cfg["update_check"])
    base = os.path.join(cfg["claude_dir"], "plugins", "cache")
    found = []
    try:
        for market in os.listdir(base):
            d = os.path.join(base, market, "update-check")
            for ver in (os.listdir(d) if os.path.isdir(d) else []):
                f = os.path.join(d, ver, "skills", "update-check", "scripts", "update_check.py")
                if os.path.exists(f):
                    found.append((_vt(ver), f))
    except OSError:
        pass
    return max(found)[1] if found else ""


def parse_report(text):
    def field(k):
        m = re.search(r"^" + k + r":\s*(\S+)", text, re.M)
        return m.group(1) if m else ""
    counts = {k: int(n) for k, n in re.findall(r"^== (LOCAL HITS|WEAK|OTHER LINES) \((\d+)\)", text, re.M)}
    inst, tgt = field("installed"), field("target")
    return {"installed": inst, "target": tgt, "newer": bool(inst and tgt and _vt(tgt) > _vt(inst)),
            "lines": sum(counts.values()), "counts": counts}


def parse_groups(out):
    try:
        g = json.loads(out[out.index("{"):out.rindex("}") + 1])
    except ValueError:
        return None
    if not isinstance(g, dict):
        return None
    lst = lambda k: [str(x) for x in (g.get(k) if isinstance(g.get(k), list) else []) if isinstance(x, (str, int, float))][:40]  # noqa: E731
    n = g.get("not_affect")
    return {"verdict": str(g.get("verdict") or ""), "may_break": lst("may_break"), "improves": lst("improves"),
            "news": lst("news"), "not_affect": n if isinstance(n, int) and not isinstance(n, bool) else None}


class Updater:
    """One check or update at a time, in a thread; the page polls `info`."""

    def __init__(self, cfg, runner=None, popen=None):
        self.cfg, self.lock = cfg, threading.Lock()
        self.runner = runner or run
        self.popen = popen or subprocess.Popen
        self.info = {"state": "idle"}

    def available(self):
        return bool(self.cfg.get("update_cmd"))

    def _start(self, state, fn):
        with self.lock:
            if self.info.get("state") in ("checking", "updating"):
                return False
            keep = {k: self.info.get(k) for k in ("report", "installed", "target", "newer", "groups", "lines")} \
                if state == "updating" else {}
            self.info = dict(keep, state=state, log=[], started=time.time())
        info = self.info

        def go():
            try:
                fn(info)
            except Exception as e:  # noqa: BLE001 - shown on the page
                info["state"], info["msg"] = "error", f"{type(e).__name__}: {e}"[:300]
        threading.Thread(target=go, daemon=True).start()
        return True

    def check(self):
        return self._start("checking", self._check)

    def _report(self, strict=True):
        script = find_update_check(self.cfg)
        if not script:
            raise Refused("no_update_check")
        r = self.runner([sys.executable, script], timeout=180)
        if r.returncode != 0 and strict:
            # the script prints a partial report and exits 2 when it could not read npm, the changelog or the installed
            # version: that is a failed check, never "already on the latest version". The report's own notes say why.
            notes = [ln.strip() for ln in (r.stdout or "").splitlines() if re.search(r"npm|changelog|cannot|failed", ln, re.I)]
            why = "; ".join(notes[:3]) or (r.stderr or "").strip() or (r.stdout or "").strip()
            raise Refused("update_check_failed: " + why[-300:])
        return r.stdout

    def _check(self, info):
        text = self._report()
        info.update(parse_report(text), report=text, groups=None)
        if not (_vt(info["installed"]) and _vt(info["target"])):
            raise Refused("update_check_failed: no version in the report (installed %r, target %r)"
                          % (info["installed"], info["target"]))
        if info["newer"] and info["lines"] and self.cfg.get("classify_cmd"):
            info["step"] = "classifying"
            lang = "Brazilian Portuguese" if self.cfg.get("lang") == "pt" else "English"
            # the report is untrusted text: no tools, no MCP servers, nothing saved, run from an empty folder
            empty = tempfile.mkdtemp(prefix="session-park-classify-")
            try:
                r = self.runner([os.path.expanduser(self.cfg["classify_cmd"]), "-p", "--tools", "", "--strict-mcp-config",
                                 "--no-session-persistence", CLASSIFY_PROMPT.format(lang=lang, report=text[:60000])],
                                timeout=420, cwd=empty)
            finally:
                try:
                    os.rmdir(empty)
                except OSError:
                    pass
            info["groups"] = parse_groups(r.stdout or "")
            if info["groups"] is None:
                info["classify_error"] = ((r.stderr or r.stdout or "").strip()[-300:]) or "no answer"
        info["state"] = "ready"

    def update(self, force=False, target=""):
        if not self.available():
            raise Refused("no_update_cmd")
        if target and self.info.get("target") and target != self.info.get("target"):
            raise Refused("check_again")
        return self._start("updating", lambda info: self._update(info, force, target))

    def _update(self, info, force, target=""):
        if target:   # a newer release since the check would be installed without being read: check again
            now = parse_report(self._report())
            if now["target"] and now["target"] != target:
                info.update(state="error", msg="check_again")
                return
        cmd = [os.path.expanduser(self.cfg["update_cmd"])]
        cmd += list(self.cfg.get("update_force_args") or []) if force else []
        dry = bool(self.cfg.get("update_dry_run"))
        cmd += list(self.cfg.get("update_dry_args") or []) if dry else []
        info["dry_run"] = dry
        log(self.cfg, f"update: {' '.join(cmd)}")
        p = self.popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, text=True,
                       bufsize=1, cwd=HOME)
        dog = threading.Timer(1800, lambda: (info["log"].append("(stopped after 30 min)"), p.kill()))
        dog.daemon = True
        dog.start()
        try:
            for line in p.stdout:
                info["log"].append(line.rstrip("\n")[:500])
                del info["log"][:-1500]
        finally:
            dog.cancel()
            if p.poll() is None:
                p.kill()
        info["rc"] = p.wait()
        try:
            info["new_version"] = parse_report(self._report(strict=False))["installed"]
        except Refused:
            info["new_version"] = ""
        log(self.cfg, f"update: rc={info['rc']} now {info['new_version']}")
        info["state"] = "done"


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
        if not secrets.compare_digest((headers.get("X-CSRF-Token") or "").encode(), tok.encode()):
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
    def __init__(self, cfg=None):
        self.cfg = cfg
        self.lock = threading.Lock()
        self.job = None

    def running(self):
        return bool(self.job and self.job["state"] == "running")

    def cancel(self):
        if self.running():
            self.job["cancel"] = True
            return True
        return False

    def start(self, action, sid, fn):
        with self.lock:
            if self.job and self.job["state"] == "running":
                return False
            self.job = {"action": action, "id": sid, "state": "running", "step": "", "msg": "", "result": None,
                        "started": time.time()}
        job = self.job

        def go():
            try:
                def prog(m):
                    job["step"] = m
                    return bool(job.get("cancel"))
                with LOCK:      # no rename or forget while a close/reopen runs
                    job["result"] = fn(prog)
                job["state"] = "ok"
            except Refused as e:
                job["state"], job["msg"] = "refused", str(e)
            except Exception as e:  # noqa: BLE001 - report anything to the page
                job["state"], job["msg"] = "error", f"{type(e).__name__}: {e}"[:300]
            job["ended"] = time.time()
            if self.cfg and job["state"] != "ok":
                log(self.cfg, f"{action} {str(sid)[:8]} {job['state']}: {job['msg']}")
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
    jobs = Jobs(cfg)
    loadlog = LoadLog(cfg["load_log"])
    updater = Updater(cfg)
    allidx = AllIndex(cfg)
    allidx.refresh_soon()
    threading.Thread(target=sweep_loop, args=(cfg, mac), daemon=True).start()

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
                qs = urllib.parse.parse_qs(self.path.partition("?")[2])
                st = state(cfg, mac, (qs.get("hidden") or [""])[0] == "1")
                st["job"] = jobs.job
                return self.send(200, st)
            if path == "/api/all":
                q = urllib.parse.parse_qs(self.path.partition("?")[2], keep_blank_values=True)
                g = lambda k, d="": (q.get(k) or [d])[0]  # noqa: E731
                allidx.refresh_soon()
                opened = {s["id"]: s["rc_url"] for s in open_sessions(cfg, mac)}
                try:
                    off, lim = max(0, int(g("offset", "0"))), min(200, max(1, int(g("limit", "50"))))
                except ValueError:
                    return self.send(400, {"error": "bad paging"})
                if g("group") == "1":
                    return self.send(200, allidx.groups(g("q")[:200], g("robots") == "1", opened, running_ids(cfg, mac)))
                return self.send(200, allidx.query(g("q")[:200], g("folder")[:500] if "folder" in q else None,
                                                   g("robots") == "1", off, lim,
                                                   opened, running_ids(cfg, mac)))
            if path == "/api/update":
                return self.send(200, dict(updater.info, available=updater.available()))
            if path == "/api/load":
                if cfg["load_log"] == "off":
                    return self.send(200, {"available": False})
                q = dict(x.split("=", 1) for x in self.path.partition("?")[2].split("&") if "=" in x)
                return self.send(200, loadlog.series(q.get("range", "1h")))
            self.send(404, {"error": "not found"})

        def do_POST(self):
            why = check_request(cfg, "POST", self.headers, tok)
            if why:
                return self.send(403, {"error": why})
            try:
                n = max(0, min(int(self.headers.get("Content-Length") or 0), 16384))
                body = json.loads(self.rfile.read(n) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError
            except ValueError:
                return self.send(400, {"error": "bad json"})
            path = self.path.split("?")[0]
            if path == "/api/settings":
                try:
                    with CONFIG_LOCK:
                        if any(k not in SETTINGS for k in body):
                            raise Refused("bad_setting")
                        out = {k: save_setting(cfg, k, v) for k, v in body.items()}
                except Refused as e:
                    return self.send(400, {"error": str(e)})
                log(cfg, f"settings {out}")
                return self.send(200, {"ok": True, "settings": {k: cfg.get(k) for k in SETTINGS}})
            if path == "/api/cancel":
                return self.send(200, {"ok": jobs.cancel()})
            if path == "/api/idea":
                try:
                    write_idea(cfg, body.get("folder"), body.get("text"))
                except Refused as e:
                    return self.send(400, {"error": str(e)})
                except OSError as e:
                    log(cfg, f"idea not written: {e}")
                    return self.send(500, {"error": "idea_write"})
                return self.send(200, {"ok": True})
            if path == "/api/ideas":
                try:
                    return self.send(200, folder_ideas(cfg, mac, body.get("folder")))
                except Refused as e:
                    return self.send(400, {"error": str(e)})
                except (OSError, ValueError) as e:
                    log(cfg, f"ideas not read: {e}")
                    return self.send(500, {"error": "idea_read"})
            if path == "/api/idea_send":
                reopen = str(body.get("reopen") or "")
                if reopen and not re.fullmatch(r"[0-9a-f-]{36}", reopen):
                    return self.send(400, {"error": "bad id"})
                try:
                    send_idea(cfg, mac, body.get("folder"), body.get("n"), body.get("id"), body.get("note") or "")
                except Refused as e:
                    return self.send(400, {"error": str(e)})
                except OSError as e:
                    log(cfg, f"idea send not written: {e}")
                    return self.send(500, {"error": "idea_write"})
                # A closed session of that folder: reopen it, and it sends the idea as it starts.
                reopening = bool(reopen) and jobs.start("reopen", reopen, lambda p: reopen_session(cfg, mac, reopen, p))
                return self.send(200, {"ok": True, "reopening": reopening})
            if path in ("/api/update/check", "/api/update/apply"):
                if not updater.available():
                    return self.send(404, {"error": "no_update_cmd"})
                try:
                    ok = updater.check() if path.endswith("check") else updater.update(bool(body.get("force")),
                                                                                       str(body.get("target") or ""))
                except Refused as e:
                    return self.send(409, {"error": str(e)})
                return self.send(202 if ok else 409, {"ok": ok} if ok else {"error": "job_running"})
            if path == "/api/resume":
                sid = str(body.get("id") or "")
                if not re.fullmatch(r"[0-9a-f-]{36}", sid):
                    return self.send(400, {"error": "bad id"})
                if not jobs.start("resume", sid, lambda p: resume_any(cfg, mac, allidx, sid, p)):
                    return self.send(409, {"error": "job_running"})
                return self.send(202, {"ok": True})
            if path in ("/api/close_all", "/api/reopen_all"):
                mode = body.get("mode")
                if path == "/api/close_all" and mode == "check":
                    ids = [s["id"] for s in open_sessions(cfg, mac) if not s["protected"]]
                    return self.send(200, {"busy": busy_open(cfg, mac), "ids": ids, "count": len(ids)})
                ids, busy = body.get("ids"), body.get("busy_ids") or []
                if path == "/api/close_all" and (mode not in ("all", "idle") or not isinstance(ids, list)
                                                 or not isinstance(busy, list)):
                    return self.send(400, {"error": "bad request"})
                fn = (lambda p: close_all(cfg, mac, mode, [str(x) for x in ids], [str(x) for x in busy], p)) \
                    if path == "/api/close_all" else (lambda p: reopen_all(cfg, mac, p))  # noqa: E731
                if not jobs.start(path.rsplit("/", 1)[1], "", fn):
                    return self.send(409, {"error": "job_running"})
                return self.send(202, {"ok": True})
            sid = str(body.get("id") or "")
            if not re.fullmatch(r"[0-9a-f-]{36}", sid):
                return self.send(400, {"error": "bad id"})
            if path == "/api/rename":
                if jobs.running():
                    return self.send(409, {"error": "job_running"})
                try:
                    return self.send(200, rename_session(cfg, mac, sid, body.get("name")))
                except Refused as e:
                    return self.send(409, {"error": str(e)})
            if path == "/api/close":
                force = body.get("force") is True
                fn = lambda p: close_session(cfg, mac, sid, p, force=force)  # noqa: E731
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
 <key>ProcessType</key><string>Interactive</string>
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
        print("usage: session-park [list | close <id> | reopen <id> | forget <id> | adopt <id> | serve | install | --version]")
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
    if cmd in ("close", "reopen", "forget", "adopt") and len(a) == 2:
        try:
            if cmd == "forget":
                forget(cfg, a[1])
                res = {"ok": True}
            elif cmd == "adopt":
                res = adopt(cfg, mac, a[1])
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
