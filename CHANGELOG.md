# Changelog

## 0.15.0 - 2026-12-16

- New setting `hide_first_prompts` (default `[]`): sessions whose very first message starts with one of these prefixes are hidden on their own, with the reason "robot", in Suggested, Open, Closed and the All tab, and counted in the same "N hidden" button. A slash command is written `/name` (for example `/plugin:command`), any other prompt as the start of its text. Use it for sessions a scheduler opens with a fixed command.

## 0.14.0 - 2026-12-15

- Close and Reopen work while iTerm does not answer (a heavily loaded Mac). Close no longer refuses with `iterm_no_answer`: it stops Claude and kills the tmux session as before, checks the tmux session is really gone (up to 3 tries), and leaves the iTerm tab in `tabs.json` to be closed later. Reopen checks iTerm first (a 15 s window count); if iTerm does not answer it starts the conversation in a new detached tmux session (`claude-retry-sp-*`, Remote Control on, same command as the normal path), so it can be used from the phone, and the result has `window: null` and `detached`. After an iTerm failure, iTerm is skipped for 90 s so a Close all does not wait 20 s per session. Known limit: when iTerm comes back it does not attach a window to that tmux session; attach it by hand with `tmux attach -t <name>`.
- New sweep in the server, every 60 s: kills a `claude-retry-*` tmux session that has had no Claude under any of its panes (grandchildren included, the auto-retry launcher counts as Claude) and no live session file for 2 minutes; closes an iTerm tab that Session Park knows (opened or closed by it, or a client of a `claude-retry-*` tmux) when its tmux session is gone and only an idle shell is left on its terminal. Tabs it cannot close because iTerm is silent are retried; a record older than 24 h is dropped. Every kill and every closed tab is in the log.
- Refusals and failures of Close, Reopen and the other jobs are now written to the log (before, a refusal left no trace).
- Fix: `background check failed: UnicodeDecodeError` (a command output cut in the middle of a UTF-8 character); command output is now decoded with replacement.

## 0.13.0 - 2026-12-15

- Test sessions and subsessions hide on their own. A session whose folder is under a temporary folder (`/tmp`, `/var/folders`), has a `scratchpad`, `_wip` or `_linux-test` folder in its path, or is a subsession (its transcript starts with Code Mode's `repl-mode` entry) is left out of Suggested, Open, Closed and the All tab. A "N hidden" button under the lists shows them (tap again to hide); the All tab's "show robots" box became "show hidden" and counts them too. New settings `hide_cwd` (folder patterns; `[]` turns it off) and `hide_subsessions`. `/api/state` leaves them out and returns a `hidden` count; `/api/state?hidden=1` returns everything, each marked with `hide`.

## 0.12.2 - 2026-12-15

- Reopen no longer times out on a heavily loaded Mac. Cause (seen at load ~140): the AppleScript call to iTerm was cut at 60 s by session-park, and AppleScript itself gives up on iTerm at 120 s ("AppleEvent timed out -1712"); the wait for the session to come back counted passes, not seconds, so it ran past its 90 s. Now the new-window call runs under a 160 s limit, the wait is a 150 s deadline in real time, and a failed iTerm call is written to the log.

## 0.12.1 - 2026-12-13

- The lightbulb box keeps the field for a new idea under the list (no separate box): each idea has its own Send, which opens an optional note and Send to session; below the list, New idea and Save idea as before.

## 0.12.0 - 2026-12-13

- The lightbulb now shows the ideas on that folder's idea shelf (idea-shelf 0.6.0+, through its `idea-shelf-ideas` command), numbered, and whether a session is open there. Pick one, add an optional note and Send to session: the folder's session hands it to Claude to implement within about 10 s; with none open it waits for the next one, and on a Closed row the session is reopened and sends it as it starts. New idea keeps the old box. New endpoints `/api/ideas` and `/api/idea_send`; new setting `idea_shelf_ideas`.

## 0.11.1 - 2026-12-12

- The search box has an X (44 px, easy to tap on a phone) that shows only while there is text. It clears the search
  and goes back to the list of the tab you were on.

## 0.11.0 - 2026-12-12

- A lightbulb button on every row (open, closed and the All tab) opens a box to write or dictate an idea for that
  session's folder. The server leaves it as one file in the idea-shelf plugin's inbox (`idea_inbox`, default
  `$IDEA_SHELF_INBOX` or `~/.local/share/idea-shelf/inbox`), never over another file; an open session of the folder
  puts it on its idea shelf tagged `[ext]`. `POST /api/idea` takes `{folder, text}`: an existing absolute folder and
  1 to 1000 characters.

## 0.10.0 - 2026-12-12

- Sessions that end without session-park (killed from a shell, crashed, or all of them after a Mac restart) now show
  in the Closed list with Reopen and an "ended outside" tag. The server keeps the open sessions of its last look in
  `seen.json` (state folder); one that is gone, was not closed here, is not running anywhere and whose process is dead
  joins the list once. A `/clear` (same process, new id) is not taken for an ending.
- `session-park adopt <id>` puts one conversation that ended earlier (before this version) in the Closed list.

## 0.9.0 - 2026-12-12

- One search box at the top of the page, with a scope: **Sessions** (the open and closed sessions of the first tab,
  filtered on the page by name, folder or id), **All** (every conversation, the same search the All tab had) or
  **Both** (the filtered sessions first, then the matching conversations under an "All" heading). The scope buttons
  show only while something is typed; the choice is kept in the browser (default Both). While searching, the tabs,
  "Close suggested", the bottom buttons and the Mac section are hidden, so a bulk button never acts on rows you do not see.

## 0.8.1 - 2026-12-10

- Fix: "Check and update Claude Code" no longer says "Already on the latest version" when the check itself failed. When
  npm or the changelog could not be read (slow or loaded Mac, no network), the update-check script prints a partial
  report with `target: unknown` and exits 2; the page took that as "no newer version". A failed check now shows the error.

## 0.8.0 - 2026-12-08

- Buttons answer at once. On tap, before any network call, the button turns into "Closing…" / "Reopening…" /
  "Stopping…" with a spinner and is disabled (Close, Reopen, Close suggested, Close all, Reopen closed, Stop; Rename
  shows the spinner on its icon). If the server takes more than 1 s to answer, a short toast says the request was sent
  and the Mac is slow. If the request fails, the button comes back and a toast shows the error.
- The server now runs with `ProcessType` = `Interactive` in its LaunchAgent, so a loaded Mac serves the page ahead of
  background work (the subprocesses it starts inherit it). Run `session-park install` once to rewrite the plist.

## 0.7.0 - 2026-12-07

- "Reopen closed" now reopens only the sessions the most recent "Close all" closed. Close all stamps each session it
  closes with the same `batch`; a session closed on its own carries none, so it is never reopened by this button.
  The button shows the count ("Reopen closed (2)") and is disabled when the last Close all left nothing to reopen.
  `/api/state` gains `batch` per closed entry and `last_batch` (the count). Reopening one session stays on each row.

## 0.6.1 - 2026-12-07

- Claude Code marks a session "shell" when its turn is over and a background shell still runs. The page showed it as
  working even when the only shells were ignored listeners (`lavish-axi poll`). Now "shell" goes through the same
  background check as "idle": only ignored listeners left = idle; a real command still running = "Agente trabalhando".

## 0.6.0 - 2026-12-07

- A session whose own turn is over but that still has a background subagent or background command running counts
  as working ("Agente trabalhando"): never suggested, and Close, Close suggested and Close all ask first, listing
  what runs. Closing it anyway marks it was_busy, so Reopen sends the resume message.
- Signals: the last `turn_duration` line of the session transcript (`pendingBackgroundAgentCount`, written by Claude
  Code at the end of each turn); the subagent transcripts for the names (a finished one ends with `end_turn`); and
  for background commands, a process under the Claude pid holding a `tasks/*.output` file open for writing. A
  "busy" status older than the end of the last turn is stale and no longer counts by itself.
- `bg_ignore` (default `lavish-axi poll`), editable in the gear: background commands that never count (long-lived
  listeners). Only the command Claude ran is shown, never its shell wrapper (which carries exported variables).
- Rename and the resume message also work while only background work runs.

## 0.5.0 - 2026-12-07

- All tab grouped by folder: one row per folder (most recent first) with how many conversations and the last
  activity. Tapping the row opens the folder's newest conversation; the chevron lists the older ones, 20 at a time,
  newest first. Search filters the conversations and keeps them under their folder (a search that hits 5 folders or
  fewer opens them). The folder drop-down is gone. `GET /api/all?group=1`; `folder=` (empty) now means the top folder.

## 0.4.1 - 2026-12-07

- Order: Suggested to close, Open, Closed and the bottom buttons first; the Mac dashboard below them.
- "Close suggested" button next to the Suggested title: always asks first, listing the sessions; one working right
  now is flagged with a warning (closing it records was_busy, so it gets the resume message when reopened), with
  "only the idle ones" as an option.
- iPhone: the settings field was 15px, so Safari zoomed in on focus and stayed zoomed. Fields are 16px now; pinch zoom
  stays allowed.

## 0.4.0 - 2026-12-07

- New **All** tab: every conversation under `all_root` with title, folder, last activity and prompts typed; search,
  folder filter, endless scroll; tap to resume in a new terminal window (refused when it already runs anywhere), open
  ones link to Remote Control. Robots hidden by default (headless/SDK runs, subagents, no prompt typed,
  `robot_prompts`). Cached index in the state folder, read incrementally.
- The new-window AppleScript gets 60 s (iTerm answered in 22 s on a loaded Mac and Reopen failed at 20 s).

## 0.3.0 - 2026-12-07

- Bottom buttons: **Close all** (asks when some sessions are working: all anyway, only the idle ones, or cancel;
  stops at the first "iTerm did not answer"), **Reopen closed** (one by one, failures reported, the rest go on) and
  **Check and update Claude Code** (update-check report sorted into four groups by `classify_cmd -p`, then `update_cmd`
  with its output streamed; exit code 2 offers `update_force_args`). New options `update_*`, `classify_cmd`.
- A working session can be closed on purpose (confirm on its card). It is saved with `was_busy`, shows a "was working"
  badge, and after Reopen the page types `resume_message` into it once it is idle with an empty input box.
- Reopen waits for Remote Control only when `reopen_cmd` asks for it.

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
