# session-park

[![test](https://github.com/lucas-saldanha-werneck/session-park/actions/workflows/test.yml/badge.svg)](https://github.com/lucas-saldanha-werneck/session-park/actions/workflows/test.yml)
[![License](https://img.shields.io/github/license/lucas-saldanha-werneck/session-park)](LICENSE)

Close the Claude Code sessions you are not using, so they stop holding memory and CPU, and reopen them later
exactly where they were. Made for a small Mac (8 GB) that runs many Claude Code sessions in iTerm2 + tmux, and for
doing it from the phone.

A page with two lists:

- **Open**: every interactive Claude Code session running inside tmux. **Close** saves the window position and the
  conversation id, ends that Claude cleanly, kills only that tmux session and closes only that iTerm window.
- **Closed**: **Reopen** opens an iTerm window at the same position and size and runs
  `claude --resume <id> --remote-control <name>`, so the conversation comes back and the session shows up again in the
  Claude app (Remote Control).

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
  "keep_focus": true
}
```

`lang`: `en` or `pt`. `keep_focus`: after a reopen, give the focus back to the app that was in front.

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
