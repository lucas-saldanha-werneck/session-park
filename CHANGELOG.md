# Changelog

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
