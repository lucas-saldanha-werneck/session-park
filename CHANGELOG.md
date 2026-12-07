# Changelog

## 0.2.0 - 2026-12-07

- Mac load on top of the page: CPU use, memory pressure (colored green / yellow / red by the macOS pressure level)
  and swap, as big numbers and charts for 1 h / 24 h / 7 d (the server buckets 24 h and 7 d), plus the apps using
  most memory and CPU now. Data from the carga-vigia log (mac-remote 0.6.0+); new `load_log` option, `"off"` hides it.
- "Suggested to close": idle sessions (not working, not protected) for `suggest_idle_min` minutes or more (default 10),
  with how long each has been idle. The threshold is set from a gear icon on the page (POST `/api/settings`, same
  CSRF checks) and saved in the config file.
- Idle time also counts the conversation file's last write, not only the session file.
- Each open session is a link to its Remote Control page (`https://claude.ai/code/session_…`; on iPhone it opens the
  Claude app). Buttons stay outside the link.
- Rename (pencil): an open, idle session gets `/rename <name>` typed into its own tmux pane, refused when busy, when
  text is typed in its input box or when the box is not on screen; the page waits up to 10 s for the new name. A
  closed session's saved name changes, and Reopen uses it. `POST /api/rename`, same CSRF checks.
- Plugin wrapper (`.claude-plugin/`, `skills/session-park/SKILL.md`) for the lucas-tools catalog.

## 0.1.1 - 2026-12-07

- Close stops before touching anything when iTerm does not answer (for example the first "python3 wants to
  control iTerm" prompt is still on screen). Before, it went on, lost the window position and left an empty window.

## 0.1.0 - 2026-12-07

- First version: page and command to close idle Claude Code terminal sessions (tmux in iTerm2) and reopen them
  in the same window position, with the same conversation and Remote Control on.
- Close saves the state first, refuses busy or protected sessions, stops only that Claude, kills only that tmux
  session (never the server) and closes only that iTerm tab. It reports the memory freed (macOS `footprint`).
- Reopen gives the focus back to the app that was in front.
- POST actions need a CSRF token, a known Host/Origin and JSON; behind a tunnel, an e-mail from Cloudflare Access.
