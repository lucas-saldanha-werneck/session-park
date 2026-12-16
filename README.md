# session-park

[![test](https://github.com/lucas-saldanha-werneck/session-park/actions/workflows/test.yml/badge.svg)](https://github.com/lucas-saldanha-werneck/session-park/actions/workflows/test.yml)
[![License](https://img.shields.io/github/license/lucas-saldanha-werneck/session-park)](LICENSE)
[![plugin score](https://img.shields.io/badge/plugin%20score-95.0%20A-brightgreen)](https://github.com/NVIDIA/SkillEvaluator)

Close the Claude Code sessions you are not using, so they stop holding memory and CPU, and reopen them later
exactly where they were. Made for a small Mac (8 GB) that runs many Claude Code sessions in iTerm2 + tmux, and for
doing it from the phone.

A page with the session lists on top and the Mac's load below them:

- **Mac**: CPU use, memory pressure and swap, with charts for the last 1 h / 24 h / 7 d, and the apps using most
  memory and CPU right now (all processes of one app summed, so `claude` shows what the sessions cost). Shown only
  when the [carga-vigia](https://github.com/lucas-saldanha-werneck/mac-remote#carga-vigia-warn-when-the-mac-is-heavy-and-stop-piling-on)
  log of the mac-remote plugin (0.6.0 or later) exists.
- **Suggested to close**: open sessions that are idle (not working) for N minutes or more (default 10; the gear
  icon changes it and saves it in the config file). Busy and protected sessions are never suggested.
  A session whose turn is over but that still runs a background subagent or background command counts as working
  ("Agente trabalhando"); `bg_ignore` (gear) lists background commands that never count, `lavish-axi poll` by default.
  **Close suggested** closes them all after a confirmation that lists them; one that started working since it was
  listed is flagged, and closing it marks it so it gets the resume message when reopened (or pick "only the idle
  ones").
- **Open**: every interactive Claude Code session running inside tmux. **Close** saves the window position and the
  conversation id, ends that Claude cleanly, kills only that tmux session and closes only that iTerm window.
- Tapping an open session opens it in the Claude app (a plain link to its Remote Control page,
  `https://claude.ai/code/session_…`, which iOS hands to the Claude app). The pencil renames a session: an open one
  gets `/rename <name>` typed into its own tmux pane (only when it is idle and nothing is typed in its input box), so
  the new name also shows in the Claude app; a closed one keeps the new name for Reopen.
- A session that ended without this page (killed, crashed, Mac restart) joins **Closed** with an "ended outside"
  tag; `session-park adopt <id>` adds one that ended before this version.
- **Closed**: **Reopen** opens an iTerm window at the same position and size and runs
  `claude --resume <id> --remote-control <name>`, so the conversation comes back and the session shows up again in the
  Claude app (Remote Control).

A second tab, **All**, lists every Claude Code conversation whose folder is inside `all_root` (default: your home
folder): title (its `/rename` name, or the first prompt you typed), folder, last activity and how many prompts you
typed, grouped by folder (one row per folder, most recent first; the row opens the newest one, the chevron lists the
older ones). Search keeps results under their folder.

The search box at the top looks in **Sessions** (open and closed), **All** or **Both**; the scope buttons appear
once you type. While a search is on, the tabs, the bulk buttons and the Mac section are hidden. Tap one to resume it in a new terminal window, the same
way as Reopen; an open one links to its Remote Control page instead, and one running elsewhere (desktop app,
background) cannot be opened twice. Robots are hidden unless "show robots" is on: headless runs (`claude -p`, entrypoint
`sdk-*`), prompts sent by an SDK caller, subagent files, conversations with no prompt typed by a person, and those whose
first prompt starts with one of `robot_prompts`. The same switch shows test-folder sessions and subsessions (see below). The index (`all-index.json` in the state folder) reads only the start
and end of each transcript plus the new bytes since the last look, keyed by size and modification time.

Each row (open, closed, and the All tab's conversations) has a **lightbulb** button. It shows the ideas on the
[idea-shelf](https://github.com/lucas-saldanha-werneck/idea-shelf) of that session's folder (idea-shelf 0.6.0 or later,
read with its `idea-shelf-ideas` command), numbered as on the shelf, and says whether a session is open there. Each
idea has a **Send** button: it opens an optional note and **Send to session**, and the session of that folder hands
the idea to Claude to implement, within about 10 s (after its current turn), with the note under it. With no session
open in the folder the send waits and the next session that opens there sends it; on a **Closed** row the session is
reopened and sends it as it starts. Under the list, the same box keeps the **New idea** field to write or dictate a new
idea for that folder: **Save idea** leaves it for the plugin (0.5.0 or later) as one file in its inbox folder; a session
open in that folder puts it on its shelf within about 10 s, tagged `[ext]`, and if none is open, the next one that opens
does. One line, up to 1000 characters. With an older idea-shelf (no
`idea-shelf-ideas`), the lightbulb opens the New idea box straight away.

At the bottom:

- **Close all**: closes every open, unprotected session, each saved first. When some are working, it asks: close all
  anyway, only the idle ones, or cancel. If iTerm does not answer it carries on through tmux and leaves the tabs for the background sweep.
- **Reopen closed**: reopens only the sessions the most recent Close all closed (the button shows the count), one by one; sessions closed one at a time or by an older Close all stay in the closed list; a failure is reported and the next one goes on.
- **Check and update Claude Code** (only with `update_cmd` set): runs the
  [update-check](https://github.com/lucas-saldanha-werneck/claude-update-check) plugin's script, sorts the changelog
  into four groups (may break here, improves things for us, other news, does not affect us) with `classify_cmd -p`,
  and on Confirm runs `update_cmd`, streaming its output. If the command exits 2 (it refused because sessions are open),
  the page offers to run it again with `update_force_args`. Running sessions are never closed by this.

A session closed while it was working (Close all anyway, or Stop and close on a working card) is marked "was working";
when it is reopened and ready, `resume_message` is typed into it so it carries on. Idle sessions reopen with nothing typed.

Safety:

- A session that is working (status `busy` in `~/.claude/sessions/<pid>.json`) is never closed; the check runs twice,
  the second time right before the stop.
- Sessions listed in `protect` (by name, folder or the start of the id) have no button.
- Only that tmux session is killed (`kill-session -t =<name>`), never the tmux server. A tmux session with more than
  one pane is refused.
- The state is written before anything is stopped.
- Desktop-app sessions and `claude --bg` sessions are not listed.

## Requirements

macOS, iTerm2, tmux, Claude Code, `/usr/bin/python3` (Xcode Command Line Tools). No other dependency.

## Install

As a Claude Code plugin (the skill, so Claude can list, close and reopen sessions for you):

```
/plugin marketplace add lucas-saldanha-werneck/lucas-tools
/plugin install session-park@lucas-tools
```

The command and the page:

```bash
git clone https://github.com/lucas-saldanha-werneck/session-park ~/.local/share/session-park-src
ln -s ~/.local/share/session-park-src/bin/session-park ~/.local/bin/session-park
session-park install        # LaunchAgent com.session-park.server, page on http://127.0.0.1:4392/
```

The first Close or Reopen from the LaunchAgent makes macOS ask whether `python3` may control iTerm: allow it.

## Command line

```
session-park list            open and closed sessions
session-park close <id>      close one (refused when busy or protected)
session-park reopen <id>     reopen one
session-park forget <id>     drop a closed one from the list without reopening it
session-park serve           run the page (what the LaunchAgent does)
```

## Config

`~/.config/session-park/config.json` (all optional):

```json
{
  "port": 4392,
  "lang": "en",
  "allowed_hosts": ["sessions.example.com"],
  "access_emails": ["you@example.com"],
  "protect": ["My main session"],
  "reopen_cmd": "cd {cwd} && claude --resume {id} --remote-control {name} -n {name}",
  "keep_focus": true,
  "suggest_idle_min": 10,
  "resume_message": "continue",
  "update_cmd": "",
  "update_force_args": [],
  "update_dry_args": [],
  "update_dry_run": false,
  "classify_cmd": "claude",
  "all_root": "~/Projects",
  "robot_prompts": [],
  "hide_first_prompts": [],
  "hide_cwd": ["/tmp", "/private/tmp", "/var/folders", "/private/var/folders", "scratchpad", "_wip", "_linux-test"],
  "hide_subsessions": true,
  "auto_prompts": [],
  "load_log": "~/Library/Logs/carga-vigia/carga.jsonl",
  "idea_inbox": "",
  "idea_shelf_ideas": ""
}
```

`lang`: `en` or `pt`. `keep_focus`: after a reopen, give the focus back to the app that was in front.
`suggest_idle_min`: minutes idle before a session is suggested for closing (1 to 1440; the page's gear icon writes it).
`load_log`: the carga-vigia log for the charts; `"off"` hides them.
`resume_message`: typed into a session that was closed while working, once it is back (`""` = nothing).
`update_cmd`: the command that updates Claude Code (empty hides the button); `update_force_args` are added on
"Update anyway", `update_dry_args` when `update_dry_run` is true (for testing). `classify_cmd`: a `claude`-like
command run with `-p` to sort the changelog (empty shows the raw report). `update_check`: path of the update-check
script (default: the newest one in the plugin cache).
`all_root`: the folder whose conversations the All tab lists. `robot_prompts`: first-prompt prefixes that mark a
robot. `auto_prompts`: prefixes of prompts typed by automation (for example an auto-resume hook), never used as a title.
`hide_cwd`: sessions whose folder matches one of these are hidden from Suggested, Open and Closed (and from All) and counted in a "N hidden" button under the lists; one tap shows them, another hides them again. A pattern starting with `/` is a folder and everything under it; any other is a folder name that may appear anywhere in the path (`*` and `?` allowed). `[]` hides nothing. `hide_subsessions`: also hide subsessions (claude-sub, Code Mode), recognised by the `repl-mode` entry Code Mode writes at the start of the transcript; `false` shows them.
`hide_first_prompts`: sessions whose very first message starts with one of these are hidden like test folders (reason "robot"), in the lists and the All tab. A slash command is written `/name` (`/plugin:command`; arguments follow after a space), anything else is the start of the typed text. `[]` hides nothing.
`idea_shelf_ideas`: path of idea-shelf's `idea-shelf-ideas` command (empty = the newest version in the plugin cache).
`idea_inbox`: where the lightbulb leaves ideas (empty = `$IDEA_SHELF_INBOX`, or idea-shelf's default
`~/.local/share/idea-shelf/inbox`).

### What the charts show

All numbers come from carga-vigia, one measurement a minute; 24 h is averaged in 5-minute buckets and 7 d in
30-minute buckets (the CPU readout also gives the bucket's peak).

- **CPU use**: share of all cores busy since the previous measurement (Mach CPU tick counters), 0 to 100%.
- **Memory pressure**: 100 minus the free percentage that macOS's `memory_pressure` reports
  (`kern.memorystatus_level`). The line is colored by the system's pressure level
  (`kern.memorystatus_vm_pressure_level`): green normal, yellow warning, red critical, like Activity Monitor.
  The readout also gives memory used = app + wired + compressed (Activity Monitor's "Memory Used").
- **Swap in use**: `vm.swapusage`.
- **Apps now**: resident memory (RSS) and `ps` CPU of each app's processes. RSS leaves out compressed and swapped
  memory, so it is lower than the app's real footprint.

Measurements from carga-vigia before 0.6.0 have no CPU or pressure: those parts of the chart stay empty.

## Reaching it from the phone

The server listens on 127.0.0.1 only. To use it away from the Mac, put it behind an authenticating proxy, for example
a Cloudflare Tunnel with a Cloudflare Access application in front of the host name. Add the host name to
`allowed_hosts`; with `access_emails` set, requests through that host must also carry the
`Cf-Access-Authenticated-User-Email` header with one of those e-mails (a second lock if the Access app is ever
removed). Never expose the port directly: the page can stop and start programs on your Mac.

Every action is a POST that needs the page's CSRF token (`X-CSRF-Token`), a JSON body and, when the browser sends
one, an `Origin` from an allowed host.

## Files

- State: `~/.local/state/session-park/closed.json`, log `session-park.log` next to it.
- LaunchAgent log: `~/Library/Logs/session-park.out.log`.

## License

MIT

Built with Claude Code.
