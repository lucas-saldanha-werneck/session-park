---
name: session-park
description: Close idle Claude Code terminal sessions and reopen them later in the same window, with the same conversation and Remote Control. Use when the user says "close the idle sessions", "free memory on the Mac", "which sessions can I close?", "park this session", "reopen the session I closed", "session-park", or asks for the sessions page, its link or its CPU/memory charts.
version: "0.11.0"
metadata:
  author: Lucas Saldanha Werneck
  tags: [sessions, memory, tmux, iterm2, macos]
---

# session-park

Closes Claude Code sessions that run in tmux inside iTerm2 (saves the window position and the conversation id,
ends that Claude, kills only that tmux session, closes only that window) and reopens them at the same position
with `claude --resume <id>` and Remote Control. A page (default http://127.0.0.1:4392/) shows the Mac's CPU, memory
pressure and swap, sessions suggested for closing, and the open and closed lists.

The command is `session-park` (after the install in the README) or `python3 "${CLAUDE_PLUGIN_ROOT}/bin/session-park"`.

| User wants | Command |
|---|---|
| See open and closed sessions | `session-park list` |
| Close one | `session-park close <id>` |
| Reopen one | `session-park reopen <id>` |
| Drop a closed one from the list | `session-park forget <id>` |
| Close or reopen everything | the page's Close all / Reopen closed buttons (ask the user first); Reopen closed only brings back what the last Close all closed |
| Run the page at login | `session-park install` (LaunchAgent `com.session-park.server`) |

## Rules

1. Never close the session you are running in, a busy session, or one the user did not name or agree to. Show
   `session-park list` first and ask which ones.
2. Close refuses busy and protected sessions and sessions with more than one tmux pane: report the reason, do not
   work around it.
3. The first close or reopen from the LaunchAgent makes macOS ask whether `python3` may control iTerm. If the result
   is `iterm_no_answer`, that prompt is on screen: nothing was closed.
4. macOS only (iTerm2 through AppleScript). Sessions of the desktop app and `claude --bg` are never listed.
5. The charts need the carga-vigia log of the mac-remote plugin (0.6.0 or later); without it the page shows only the lists.
