# Changelog

## 0.2.0 - 2026-12-07

- Mac load on top of the page: CPU use, memory pressure (colored green / yellow / red by the macOS pressure level)
  and swap, as big numbers and charts for 1 h / 24 h / 7 d (the server buckets 24 h and 7 d), plus the apps using
  most memory and CPU now. Data from the carga-vigia log (mac-remote 0.6.0+); new `load_log` option, `"off"` hides it.
- "Suggested to close": idle sessions (not working, not protected) for `suggest_idle_min` minutes or more (default 10),
  with how long each has been idle. The threshold is set from a gear icon on the page (POST `/api/settings`, same
  CSRF checks) and saved in the config file.
- Idle time also counts the conversation file's last write, not only the session file.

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
