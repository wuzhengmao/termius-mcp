# termius-mcp

**中文版：[README.zh-CN.md](README.zh-CN.md) · 中文安装说明：[docs/INSTALL.zh-CN.md](docs/INSTALL.zh-CN.md)**

An MCP server that lets an AI agent work in the terminal tabs you **already have open** in
[Termius](https://termius.com), with guard rails for letting several agents share one Termius.

- The agent never sees passwords or private keys: you log in through Termius as usual, the agent
  types into the tab. With `sudo=true` Termius types its own saved password for the host inside its
  renderer, so even then the password never reaches this server.
- Connections are only ever made to hosts already saved in Termius, never to an address the agent
  chose.
- Text is read from the xterm.js buffer (no screenshots, no OCR).
- Every command the agent runs is visible in your terminal and in the agent conversation.

> **Read [SECURITY.md](SECURITY.md) before using this.** It requires Termius to run with a
> debug port open, which exposes your decrypted vault to every process on the machine while it is open.

Verified against Termius 10.1.3 (Electron 43.5.1) on macOS and Termius **10.4.1**
(Electron 43.8.1 / Chrome 150.0.7871.250) on Windows 11. It relies on Termius internals that
are not a public API, so a Termius update can break it.

## What kind of MCP is this?

It is an **app-internals MCP over the Chrome DevTools Protocol (CDP)**: it drives a desktop
Electron app the way browser-automation MCPs drive a web page, but one level lower than the DOM.

| | Browser / DOM MCPs (Playwright, Puppeteer) | GUI / computer-use MCPs | termius-mcp |
|---|---|---|---|
| Transport | CDP or WebDriver | Screenshots, mouse and keyboard events | CDP (`Runtime.evaluate` on Termius' renderer) |
| Reads | DOM elements, accessibility tree | Pixels (OCR / vision) | Termius' React/Redux state and the xterm.js text buffer |
| Acts by | Clicking and typing into DOM elements | Moving the mouse, pressing keys on screen | Calling `terminal.input()` on the terminal object |
| Needs the tab on screen | Yes | Yes | No |
| Output is | Page text and element refs | A picture to interpret | Exact text, no OCR errors |

Why not the DOM: Termius draws the terminal on an xterm.js canvas, so the text is not in the DOM
at all, and a screenshot would have to be read back by OCR, where one wrong character in a path or
IP changes the meaning. So the server injects a small script (`bridge.js`) into the renderer,
locates the live objects through React internals, and reads and writes them directly.

What that means in practice:

- **Needs a debug port.** Termius must be started with `--remote-debugging-port`; see [SECURITY.md](SECURITY.md).
- **Tied to Termius internals.** No public API is used, so an app update can break it.
- **Not a general browser tool.** It refuses any page that is not Termius' own main window.
- **Not a remote-shell tool.** It cannot dial an address of its own: it uses tabs you already
  logged in, and `connect_host` opens only hosts saved in Termius, with Termius' own credentials.

## Features

| Area | What you get |
|---|---|
| Read | `list_hosts`, `list_keychain` (names only, whitelisted fields), `list_terminal_sessions`, `read_terminal` (screen, full scrollback, or only what is new since your last read) |
| Execute | `run_command` types one command, waits for the prompt to return, and returns that command's output and its exit code (echo, prompt and the command text stripped). `run_bash` runs one line with **bash semantics** on any tab: on a Windows PowerShell/cmd/fish tab the line goes to Git Bash through a file, so `&&`, `||`, pipes, `$(...)` and redirections mean what they mean in bash; on a POSIX tab it is exactly `run_command` |
| Shells | The interactive shell is identified per tab at runtime -- POSIX (bash/zsh/sh), PowerShell, cmd or fish -- never from the connection protocol, and the answer is cached. The exit code is read in that shell's own way: `$?` on POSIX, `$LASTEXITCODE`/`$?` on PowerShell, `ERRORLEVEL` on cmd, `$status` on fish. `shell_info` shows the identification; `reset_shell` forgets it and probes again |
| Several hosts at once | `run_on_host` connects, claims, runs and releases by itself, over one host or a list of them, with per-host output and exit code, and optional repeat sampling |
| tmux hosting | After the shell is up, tmux is probed (inside WSL on Windows, never native). When present the tab is attached to one shared session per host, always named `agent` -- every client and every `session_tag` uses it. Work windows are named `<client-prefix>-<session_tag>` (`dsh-tmux-mcp`, `cc-mti-platform`, ...; `-2`/`-3` for more, `<prefix>-tmp-<token>` for a temporary tab; a legacy `work` window is renamed in place to this format), keep their first pane as a dashboard and hold up to 3 task panes each (left/right, then right split, then left split; a fourth concurrent task opens another window). Window- and pane-level `@agent_owner` keeps each client's windows and panes isolated inside the shared session: one client never reuses, rewrites or reclaims another's. A **control pane** exists only when the out-of-band channel is unavailable: the server first borrows this identity's primary dashboard pane (after proving the render loop is alive), and creates an independent `kcctl-*` window only when no dashboard is borrowable or its state is suspicious. Keystrokes are routed to it only after a verified switch; a borrowed dashboard is restored with its panel intact once the channel has been stable for a grace period, and an independent control window is reclaimed. Completion is the exit-code marker, never a prompt. A timed-out task keeps its pane; `tmux_status` shows the pool, `tmux_reclaim` clears idle panes. Without tmux the tab stays in plain mode, and `install_tmux` installs it only when the human agrees. `TERMIUS_TMUX=off` disables automatic probing/attaching |
| Root | `sudo=true` on `run_command`, `run_on_host` and `run_script`: Termius types its own saved password for the host; this server neither reads nor returns it |
| Files | `put_file` and `get_file` stream through Termius' own SFTP channel: no terminal output, no 256 KB keyboard cap, and works for password-only hosts because it reuses the SSH connection Termius already holds. `run_script` uploads its multi-line script through the terminal on a POSIX host; on a local PowerShell tab the script is written to a file on this machine and run from there |
| Session tags | Every tab tool accepts an optional `session_tag`. The full identity is `(client prefix, session_tag)`: the prefix comes from the process (`TERMIUS_CLIENT` / `CLAUDECODE` / `DSH_SESSION_ID`, else `agent`) and the tag from the call. Tabs are reused and isolated only within the exact pair, so a dsh caller and a cc caller using the same tag still never see, claim, reuse or close each other's tabs. Omitted, only one-shot work is possible: `run_command` / `run_script` (and `run_on_host` / `put_file` / `get_file` with a host) open a temporary tab or connection, run, and close it on success, failure or timeout; `open_local_tab`, claims, reads, sends, `rename_tab` and `close_*` are refused with an error naming `session_tag` |
| Low-level input | `send_text` (no Enter), `send_key` (enter, ctrl-c, ctrl-u, arrows, ...) |
| Connect | `connect_host` gives the calling identity a tab for a **saved** host: it reuses a tab of that host that **this identity's** earlier `connect_host` opened (and nobody else has claimed), and opens a new tab of the current window otherwise. Tabs a human or another identity opened are never reused implicitly. The tab is claimed for the identity, and a new one is probed for its OS, kernel, arch, shell and iproute2 version. Without a tag only `dry_run=true` is allowed; `run_on_host` is the untagged, self-closing path |
| Local terminal | `open_local_tab` **reuses this identity's idle Local Terminal tab** when it is at a prompt; if the tab is busy or dirty it waits a short bounded time and then opens another, never interrupting the program. `new_tab=true` forces a separate tab. The user's own Local Terminal is never reused, claimed or touched. New tabs are auto-named `<client prefix>-<session_tag>` (`cc-` for Claude Code, `dsh-` for DSH, `agent-` otherwise), with `-2`/`-3` for further tabs; `rename_tab` changes a title explicitly. Reuse keeps the tab's working directory and shell variables (one continuous work tab); pass `new_tab=true` for a clean shell. Opening a new tab activates the Termius window, because the point of this tool is that you can watch the agent work; `close_all` hands the focus back. A tag is required |
| Diagnosing a failed connect | The tab's own text is classified: nothing answered, refused port, rejected credentials, host-key prompt waiting, name does not resolve. A tab that printed nothing is reported as packets dropped on the way out |
| Multi-agent safety | `claim_terminal` / `release_terminal` under a `(client prefix, session_tag)` identity; one input call per tab at a time; same-identity calls serialised by an identity lock; input refused when the tab list is incomplete (multiple windows) |
| Tab cleanup | `close_tab` closes one tab, `close_all` closes every tab this identity opened, and `run_on_host(close_after=true)` closes only the tabs that call itself newly opened. A user's tab or another identity's tab is always refused |
| Output filtering | ANSI stripped, trailing whitespace trimmed, blank runs collapsed, output over 200 lines keeps head and tail with an omitted-lines marker |
| Wide characters | Soft-wrapped rows are re-joined into logical lines; CJK and emoji are handled (verified with 130 wide characters across several rows) |
| Background tabs | Tabs are located through Termius' terminal pool, so tabs that are not on screen can be read and typed into (verified by simulation; see SECURITY.md) |
| Tool annotations | Read tools are marked read-only, `run_command` destructive, so a client can auto-approve only the safe ones |

Not included: opening a new window, connecting to an address that is not a saved host, resizing.

## Tools

Every tool also accepts an optional `session_tag` (see **Claims and session tags**). The
full identity is `(client prefix, session_tag)`; the prefix is derived from the process
and is never a tool parameter. The signatures below omit `session_tag` to keep the table
readable; where it is required, the description says so.

| Tool | Kind | Description |
|---|---|---|
| `list_hosts(query?)` | read | Saved hosts: label, `user@address:port`, group, auth type (`key`/`password`/`none`), jump-host count, and the OS Termius recorded if it has one. `query` filters by label, address or group. The first line is `[server <version>]`, identifying which server.py this process loaded |
| `list_keychain()` | read | Identities (only whether a password exists), SSH key names, hardware key names, known-host key types |
| `list_terminal_sessions(session_tag?)` | read | Open tabs visible to the identity: id prefix, name, protocol, address, connection state, `active`, `background`, claim owner. With a tag: the same `(client prefix, session_tag)` tabs plus user tabs (marked `user tab`); other prefixes/tags, temporary tabs and legacy records are hidden. Without a tag: only user tabs and a note that agent tabs cannot be identified. The first line is `[server <version>]`, identifying which server.py this process loaded |
| `read_terminal(session?, lines=40, scrollback=false, new_only=false, session_tag?)` | read | Last `lines` lines of the screen, the whole history (capped at 200 lines), or only what appeared since this identity's previous read of that tab. The tag is required |
| `shell_info(session?, session_tag?)` | read | Which shell this tab was identified as (kind, family/version, detection time, and the line the shell itself produced as evidence). Never consults the connection protocol; the tag is required |
| `reset_shell(session?, detect=true, session_tag?)` | **execute** | Forget a tab's cached shell identification; `detect=true` probes it again now (the tab must be claimed by the tag), `detect=false` leaves the next command to probe it. In tmux mode `detect=true` is refused because the probe could land in a task pane the human is looking at; the cached answer from before attach stays valid. The tag is required |
| `connect_host(host, dry_run=false, wait=30, new_tab=false, probe=true, session_tag?)` | **execute** | For the saved host whose label equals `host` (case-insensitive): reuse a connected tab of that host that this identity's previous `connect_host` opened and that is unclaimed or already yours, and claim it; otherwise open a new tab, wait up to `wait` s (max 120) for the connection and claim it. A tab held by another identity is never taken and no duplicate is opened behind it (the call fails and names the holder). Several free tabs are ambiguous and fail. `new_tab=true` always opens a separate tab. `dry_run` opens and claims nothing and reports whether it would reuse or open. A new tab is probed for `os`, `kernel`, `arch`, `shell` and iproute2 version unless `probe=false`; a tab that never connects is classified from its own text. A new tab is auto-named `<prefix>-<session_tag>-<host>`; a reused tab is never renamed. Without a tag, only `dry_run` is allowed |
| `open_local_tab(new_tab=false, session_tag?)` | **execute** | Get a Local Terminal tab for this identity. By default it **reuses this identity's existing Local Terminal tab** when that tab is at a prompt; if the tab is running a foreground program it waits a short bounded time and then opens another, never interrupting it. `new_tab=true` always opens a separate tab. The user's own Local Terminal is never reused, claimed or touched. New tabs get an automatic title `<prefix>-<session_tag>`, with `-2`/`-3` for more tabs; reuse does not rewrite it. Opening a new tab brings the Termius window to the front, so the work is visible; reusing a tab never steals focus; `close_all` hands focus back. The tag is required. The returned session id works with `run_command`, `shell_info`, `rename_tab`, `close_tab` and `close_all` |
| `rename_tab(session, name, session_tag?)` | **execute** | Rename one terminal tab that **this identity opened**; the user's tab, another identity's tab, and an own tab claimed by another live identity are refused. The new title is remembered for later automatic numbering. The tag is required |
| `claim_terminal(session, session_tag?)` | claim | Take exclusive input rights on a tab under this identity; the tag is required |
| `release_terminal(session, session_tag?)` | claim | Give them up (only the owning identity can); the tag is required |
| `close_tab(session, session_tag?)` | **execute** | Close one terminal tab, but only if **this identity opened it**. A user tab or another identity's tab is refused with an explicit error; so is a tab another live identity has claimed. The tab's ownership/claim/shell/dirty state is removed, so a later `connect_host` opens a fresh tab instead of reusing a dead one. An already-closed tab is an explicit error. The tag is required |
| `close_all(session_tag?)` | **execute** | Close every terminal tab this identity opened and return the count. Tabs the user or another identity opened are never touched; an own tab claimed by another live identity is reported as not closed. The tag is required |
| `send_text(text, session, session_tag?)` | input | Type text without pressing Enter; rejects newlines. The tag must hold the claim. In tmux mode the text goes to the control pane (the borrowed dashboard or the fallback control window) after a verified switch |
| `send_key(key, session, pane?, session_tag?)` | input | One control key from a fixed list. The tag must hold the claim. In tmux mode the client is first switched (and confirmed) back to the control pane; ctrl-c / q / esc are delivered to the running task pane (or to `pane='%N'`), other keys to the control pane. A tmux tab is never closed because a prompt could not be matched |
| `run_command(command, session?, timeout=30, sudo=false, session_tag?)` | **execute** | One command (no newlines), `timeout` 1-600 s. Returns the output and `exit=N`; the command text is not echoed back. Works in PowerShell, cmd, POSIX and fish (the tab's shell is identified once, on first use); `sudo=true` runs it as root, with Termius typing its own saved password, on a POSIX shell only. In tmux mode it runs in a task pane; several calls can run at once, and a timeout returns the output so far as `status=running` while keeping the pane. With a tag: reuse the identity's idle tab or open a tagged one. Without: open a temporary Local Terminal, run, and close it always (so `session=` needs a tag) |
| `run_bash(command, session?, timeout=30, sudo=false, session_tag?)` | **execute** | One command line with **bash semantics** (no newlines), `timeout` 1-600 s. Use it instead of `run_command` when the line contains `&&`, `\|\|`, a pipe, `$(...)`, a redirection or bash quoting and the tab may not be a POSIX shell. A POSIX tab runs it exactly like `run_command`; a local PowerShell, cmd or fish tab hands it to Git Bash through a private file, so the tab's own shell never parses the text (quotes, `$VAR`, backslashes, `!` and Chinese arrive unchanged). After a Git Bash run the tab's current directory is moved to where bash ended, so the next `run_bash` / `run_command` starts there. `exit N` comes back as `exit=N`, a missing command as bash's 127. `sudo=true` is POSIX-only. Same tab selection and temporary-tab rules as `run_command` (`session=` needs a tag). In tmux mode it runs in a task pane like `run_command` |
| `run_on_host(hosts, command, timeout=60, sudo=false, repeat=1, interval=0, keep=false, close_after=false, goal?, stage?, session_tag?)` | **execute** | One command on one host or a list of up to 20, in a single call: connect (or reuse), claim, run, release. Per-host output and `exit=N`; a host that fails is reported and the rest still run. `repeat`/`interval` sample N times, round 1 across every host, then wait `interval` s. `keep=true` leaves the tagged tabs claimed and needs a tag. `close_after=true` closes the tagged tab(s) this call newly opened after all rounds; a reused tab is never closed, and a tab that never connected is left open for diagnosis. When the tab is in tmux mode the command runs in a task pane. Without a tag every host gets a temporary connection closed immediately after its command. `goal` / `stage` (as in `progress`) also update **each host's own** dashboard before the command, creating one in a tmux tab that has none; without them an existing dashboard gets a redacted 80-character command summary as its latest action and no dashboard is created. Dashboard updates only use the out-of-band channel (otherwise they are skipped with one note) and never change the command's result |
| `run_script(script \| local_path, host \| session, args, interpreter, timeout=120, sudo=false, keep=false, session_tag?)` | **execute** | Runs a multi-line script and returns its output and `exit=N`. On a POSIX host the script is uploaded to a temp file, run there and removed (a `#!` line is honoured, otherwise `sh`, or `interpreter` names one). In tmux mode the script is uploaded as a temp file (SFTP for SSH, a local file for a local tab) and run in a task pane, so it is never pasted through `send-keys`. On a **local PowerShell tab** the script is written to a file on this machine and run by a small wrapper, so its text never passes through PowerShell's parser (inline, PowerShell re-quotes it and a failing script reports exit 0); name the interpreter with `interpreter=` ("powershell", "bash", "python3") or give the script a `#!` line, otherwise the call is refused rather than run under a language nobody asked for. With a tag, reuse the identity's idle tab or open a tagged one; without one, a temporary remote/local tab is closed after the script. `session=` and `keep=true` need a tag |
| `put_file(remote_path, content \| local_path, host \| session, mode?, timeout=60, keep=false, session_tag?)` | **execute** | Streams a file to the host through the tab's existing SSH/SFTP connection. Nothing is typed into the terminal and there is no 256 KB keyboard cap; password-only hosts work because Termius already holds the credentials. The remote size is always checked, and md5 is read back and compared for files up to 64 MB. `mode` chmods it afterwards. Without a tag, `host=` uses a temporary connection closed after the transfer; `session=` needs a tag |
| `get_file(remote_path, host \| session, max_bytes=256*1024*1024, timeout=60, inline=false, keep=false, session_tag?)` | **execute** | Streams a file from the host through SFTP to this machine (`TERMIUS_FILE_DIR`, 0600) and returns its path, size and md5; `inline=true` also returns small text. The remote size is checked against `max_bytes` before the download; the 256 MB default is an accidental-download guard, not an SFTP limit, and can be raised when a larger file is really wanted. Without a tag, `host=` uses a temporary connection closed after the read; `session=` needs a tag |
| `tmux_status(session?, session_tag?)` | read | This tab's tmux state: session, `control-mode` (`borrowed-dashboard` / `independent-window` / `none`), active window, and every pane with control/dashboard/idle/busy, foreground command, copy-mode flag, idle time and task id. Use it to see whether a timed-out task is still running and whether the pane pool converged. A plain tab reports that it has no tmux state |
| `progress(title, steps?, note?, session?, session_tag?, focus=true)` | panel | Update the first-pane dashboard of this client's work window: a one-line title, `steps=[{text, status: done\|doing\|todo, note}]`, and one optional recent note. The server renders step numbers + ✅/▶/⬜ + notes + update time, wraps by East-Asian display width, and writes the state file atomically; nothing is typed into a pane, so running tasks are untouched. Afterwards it may move the client focus to the dashboard, but only while every attached client is on an agent-owned pane and none typed in the last ~3 s; otherwise the file is refreshed and the focus is left alone. `session_tag` is required. Plain mode / `TERMIUS_TMUX=off` report a no-op. With no `session=` it never follows the "active tab": it uses this identity's only tab, or the only tab with a recorded dashboard; several candidates are listed by name, id prefix and dashboard state, and `session=` must be given. A tab the human opened is never a target |
| `stop_dashboards(session_tag?)` | **execute** | Stop every dashboard render loop this identity has, on every host it has a tab on, and hand each dashboard pane back to its shell. A running loop is stopped through a `@@STOP@@` marker in its state file: it prints a final "stopped" panel, sets `@agent_dash_paused=1` and exits; when the file cannot be written (no out-of-band channel) a targeted C-c is used instead. A pane running a user's program is never interrupted. Every tab gets its own result line (stopped / already stopped / nothing to stop / plain mode / tab closed / failure) and one failure does not abort the rest. An ordinary `progress` never stops anything, and the next `progress` resumes a stopped loop. `session_tag` is required |
| `tmux_reclaim(session?, close_session=false, session_tag?)` | **execute** | Kill idle task panes now (busy panes, panes in copy-mode, dashboard panes and panes a human split are never touched). `close_session=true` also kills the tmux session when nothing is running and no foreign pane remains |
| `install_tmux(host? \| session? \| session_tag?, package_path?, package_url?, timeout=300)` | **execute** | Install tmux **only when the human has agreed**. Defaults to a layered installer run as root: the distro package manager first, then tmux built from source (3.8a) together with libevent 2.1.13-stable and/or ncurses 6.5 when the distro has no development headers. Every layer re-probes `tmux -V` and only `>= 3.0` counts as success, so an installer that exits 0 while leaving 2.9 is reported as a failure naming the stage and the next step. Dependent libraries are version-checked from both the system and the install prefix: if the detected libevent is below 2.1.13-stable or ncurses is below 6.5, they are rebuilt and then re-verified, not accepted just because a header exists. Downloads show bytes/total, percent and speed, mirrors and retries are called out, configure/make print compile-unit lines plus a heartbeat at most every ~10 s, and each stage reports its elapsed time (`KC_TMUX_VERBOSE=1` restores the raw build log). The source tarballs are downloaded and cached on **this** machine first (visible at `%LOCALAPPDATA%\termius-mcp\tmux-src`, `~/Library/Caches/termius-mcp/tmux-src` or `~/.cache/termius-mcp/tmux-src`; delete it or set `KC_TMUX_CACHE_DIR` to clear/redirect), then delivered over Termius' SFTP channel, so a target with no outside network still installs; only if this machine cannot fetch them either does the target download for itself. Versions, URLs and SHA-256 can be overridden with `KC_TMUX_SRC_VERSION`, `KC_TMUX_LIBEVENT_VERSION`, `KC_TMUX_NCURSES_VERSION` and the matching `_URL` / `_SHA256` variables, read from this machine's environment and forwarded to the installer. A saved Termius password is used for `sudo`, and a failure is reported with its cause instead of being hidden. Offline: `package_path` (local .deb/.rpm/.tar.gz) or `package_url` (fetched on the host) replaces the layered installer and is held to the same `>= 3.0` check. On Windows it installs inside WSL, never natively. After success tmux is re-probed and the tab continues in tmux mode without a reconnect |

`session` accepts an id prefix, a tab name (host label; `Local Terminal` for local tabs), an
address, or the `#<local_id>` from `list_hosts`, case-insensitively. Several matches are rejected
with the candidates listed. With exactly
one open tab it may be omitted; with several, read tools fall back to the active tab but **input
tools and claims always require it**.

A `session` is resolved only inside the calling identity's visible set: the same
`(client prefix, session_tag)` pair's tabs plus user-opened tabs. A tab belonging to another
prefix or tag is reported as `matches no session`, not operated on. When no `session` is
passed, `run_command` / `run_bash` / `run_script` reuse the identity's idle tab or open a
tagged one; `open_local_tab` reuses the identity's idle Local Terminal. Omitting `session_tag`
altogether selects the temporary, self-closing path described above.

`run_command` reports the exit code as `exit=N`; `run_bash` does the same (bash's 127 for a
missing command). When the command has not finished by `timeout`
(`timeout`) or looks like it is waiting for input (`waiting-for-input`, e.g. a password prompt it
did not create), there is no exit code yet and it returns `exit=?` with that status; follow up with
`read_terminal` and `send_key`. A command that did not finish also blocks the tab: the next
input call is refused until `send_key('ctrl-c')` has been seen to bring back a clean prompt.

## tmux hosting

After `connect_host`, `open_local_tab` (new tab) or `run_on_host` (new tab) gets a shell, the
server probes tmux. On Windows it probes tmux **inside WSL** (`wsl.exe -e sh -c ...`), never a
native install.

- **Present** — the tab is attached to one shared session per host, always named `agent`.
  Every client and every `session_tag` uses it; window- and pane-level `@agent_owner` keeps
  one client's windows and panes isolated from another's. Work windows are named
  `<client-prefix>-<session_tag>` (e.g. `dsh-tmux-mcp`, `cc-mti-platform`), with `-2`/`-3`
  for more and `<prefix>-tmp-<token>` for a temporary tab with no tag. A work window left
  at a legacy name (such as `work`) is renamed in place to this format when the tab
  reconfigures or the next live pane snapshot is taken; only this client's own work
  windows are touched. The status bar
  carries `[[KCTMUX]]`, `>>KC:<window><<` and `>>KCP:<pane><<`, which is how the server
  knows where the client is.
- **Task panes** — `run_command` / `run_bash` / `run_script` / `run_on_host` allocate a pane,
  `tmux send-keys` the wrapped command into it, and poll `tmux capture-pane` for the same
  `kcrc` marker the plain path uses. Each work window keeps its first pane as a dashboard and allocates up to 3 task panes behind it: left/right, then the
  right half up/down, then the left half up/down; a fourth concurrent task opens another
  window. Completion is decided by the marker only — pane borders and the status bar must not
  be mistaken for a missing prompt.
- **Typing safety** — a control pane exists only when the out-of-band channel is unavailable.
  On that path the server first tries to borrow this identity's primary dashboard pane as the
  control pane: it stops the render loop only after two different heartbeat timestamps prove the
  loop is running, and creates an independent `kcctl-*` window only when no dashboard is
  borrowable or its state is suspicious. Before every keystroke it switches the client back to
  that control pane using the prefix read from `tmux show-options -g prefix` (never assumes
  `C-b`) and the index read from `tmux list-windows` (never assumes 0/1), then confirms the
  status-bar marker.
  If it cannot confirm, it returns an error and types nothing into any pane. A human can switch
  to a task window at any time; the next agent command switches back on its own. `send_key` in
  tmux mode delivers ctrl-c / q / esc to the running task pane (or to an explicit `pane=`), not
  to whichever window is on screen.
- **Timeout and reuse** — a task still running at `timeout` returns the output produced so far
  as `status=running` and **keeps its pane**. Idle panes are reused; they are reclaimed after
  `TERMIUS_TMUX_IDLE_TTL` (default 600 s) or immediately with `tmux_reclaim`. A pane is never
  killed while it is busy, in copy-mode, if a human split it, or if it belongs to another
  client.
- **No tmux** — the tab stays in plain mode, unchanged, and the result says that tmux is absent.
  `install_tmux` installs it only when the human agrees; it runs a layered installer (package
  manager, then tmux 3.8a built from source with libevent 2.1.13-stable/ncurses 6.5 compiled in
  when the distro lacks the headers), accepts an offline package, and installs into WSL on Windows.
  The source tarballs are cached on this machine and delivered over SFTP, so an offline target
  still installs. It counts as successful only when the re-probed `tmux -V` is `>= 3.0`; anything
  less is reported as a failure with the stage it reached. After success it continues in tmux mode
  without a reconnect. `TERMIUS_TMUX=off` disables automatic probing and attaching.
- **tmux too old or unreadable** — hosting requires tmux >= 3.0, compared numerically (`3.0a`,
  `3.1b` and `next-3.6` count; `1.8` does not). An older version, an unrecognizable version
  string or an existing command with no `tmux -V` output stays in plain mode; the note reports
  the detected version, the `3.0` minimum and the upgrade advice instead of claiming tmux is
  absent. `install_tmux`'s default script still requires >= 3.3, and a too-old version now goes
  through its install/upgrade path instead of being reported as already installed.

Do not drive tmux yourself: no `tmux attach`, `tmux new-session`, `split-window`, `send-keys`
or `capture-pane` from the agent, and do not open extra tabs just to run things in parallel —
the server owns the layout and the pane pool. The tmux status bar does **not** mean a command
is unfinished.

### Dashboard pane

Every work window reserves its first pane as a **dashboard** (`@agent_state=dashboard`).
A long-lived shell loop clears that pane and re-reads a per-tab / per-identity state file
every 0.25 s (falling back to whole seconds when the host's `sleep` rejects fractions),
so one window now holds one dashboard plus at most **3 task panes**; the
fourth concurrent task opens another window exactly as before. The dashboard never
receives a task, `send_text` / `send_key` refuse it, and `tmux_reclaim` neither counts nor
kills it. It is created together with a new work window, rebuilt by the next
dispatch/snapshot after a manual `kill-pane`, and recognised again after a Termius
reconnect — the tab id is part of the state-file name, so the live snapshot restarts the
loop against the new file.

When the out-of-band channel is unavailable, this same pane is **borrowed as the
screen-path control pane** instead of creating a `kcctl-*` window. The borrow only stops
the loop after two different `刷新: HH:MM:SS` heartbeats prove it is alive; otherwise the
pane is left untouched and the independent control window remains the fallback. After the
channel recovers, the pane is restored to `@agent_state=dashboard` and the loop restarts
with the state file intact — it is never killed. `progress` keeps writing the file while
the pane is lent out, so the latest panel appears the moment it is restored.

Agents keep it current with `progress(title, steps, note, session_tag, focus=true)`.
`steps` is a list of `{text, status: done|doing|todo, note}`. The server renders the step
number, ✅/▶/⬜, an optional note, recent information and the update time, aligns and wraps
by East-Asian display width (not `len()`), and writes the state file atomically. An
update never types into a pane, so a running task is never disturbed.

The loop stops itself when the job is done (`@@END@@`) and also when it has been idle:
if the state file has not been rewritten for `TERMIUS_TMUX_DASH_IDLE` seconds (default
30 minutes; `0`/`off` disables the self-stop), it prints why it stopped, sets
`@agent_dash_paused=1` and exits, handing the pane back to the shell. A state file that
never appears counts as idle too, so a seed panel nobody updates cannot spin forever.
`progress` rewrites the file, which renews the clock and restarts a stopped loop.
`stop_dashboards(session_tag)` is the explicit "stop them all now" switch for every host
this identity is connected to.

When a tab enters tmux, expired dashboard state files on that host are removed
best-effort: only `/tmp/termius-mcp-dash-*` files owned by the same uid and untouched
for 24 hours, never a file an active client is still writing. Unreadable files are
skipped silently and a cleanup failure is only a note on the connect result.

After an update the server tries to move the focus to the dashboard. It only does so
while **every** tmux client attached to the session is on an agent-owned pane (a pane
without `@agent_owner` belongs to the user) and none of them has typed in the last ~3
seconds, read from tmux's own `client_activity`. Otherwise only the file is refreshed and
the focus stays where it is; the result says which condition blocked the switch.
Copy-mode is left alone too. With `TERMIUS_TMUX=off` or no tmux there is no dashboard and
`progress` reports a no-op.

### Sharing one tab across clients

A tab that reaches tmux mode stops carrying an identity in its **title**: it is renamed to
`tmux` on this machine and to `tmux <address>` on a remote host (e.g. `tmux 10.168.4.160`),
`<client-prefix>-<session_tag>`
becomes the name of its work **window** inside the session, and the tab's membership is
recorded in `<tab_id>.shared`. That is what lets a second identity reuse the very same tab:
a different `session_tag`, a different client prefix (`dsh-` vs `cc-`) or another MCP process
joins it instead of opening one of its own, so one host really is one tab and a DSH session and
a Claude Code session can watch each other work.

`open_local_tab`, `connect_host`, `run_on_host` and the direct-execution tools all take part, in
this order: a shared tab of the same scope, then the identity's
own idle tab, then a new tab. A shared tab wins even when this identity has another idle tab of
its own — otherwise each client keeps its own tab and the sharing is nominal. Joining types
nothing and
reads no screen — the session-level fields come from the state file, the joiner's own
`<prefix>-<session_tag>` window is created by its first command through the existing pane pool,
and a claim is taken under the usual rules. `new_tab=true` never joins; the tab it opens becomes
shared in turn (`tmux-2`, `tmux-3`, ...). `list_terminal_sessions` marks a shared tab with
`[shared <title> members=N]`.

When two agents start cold at the same time, a newly opened tab checks once more before it takes
the shared title: if a same-titled shared tab exists by then, it joins that one and closes the
tab it had just opened, so later commands land on the existing tab. The residual window — both
renaming at almost the same instant — can still leave two tabs (`tmux` and `tmux-2`); membership
records and per-window `@agent_owner` keep the two from touching each other's windows.

A shared tab is protected accordingly: `close_tab` refuses while another identity is still a
member (the record disappears once the last one leaves), automatic convergence never closes
one, the pager-escape path marks it blocked instead of closing it, and any member may take over
another identity's claim — last writer holds the tab. It also refuses the degraded screen
channel outright: with the out-of-band channel down the call fails and points at
`new_tab=true`, because typing into a screen several identities share cannot be made safe by
taking turns.

A Termius reconnect gives a tab a new id and drops its per-tab files while the tmux session
lives on. A tab titled `tmux` / `tmux <host>` with no record is re-adopted, but only once an
out-of-band `tmux has-session -t agent` succeeds: a status bar means join as-is, a clean prompt
means the tab was detached and is re-attached before joining. A tab a human merely renamed to
`tmux` is still refused when no such session exists.

## Input safety model

Input tools (`run_command`, `run_bash`, `send_key`, `send_text`) pass these checks; any failure refuses the
call and **nothing is typed**.

1. **One window.** If more than one Termius main window is open, input and claims are refused
   (see [Multiple windows](#multiple-windows)).
2. **Explicit target.** With several tabs open the tab must be named; the active tab is never guessed.
3. **Per-tab call lock.** Only one input call per tab runs at a time, across processes. A second
   caller waits up to 5 s, then is refused rather than queued behind a long command.
4. **Claim.** The tab must be claimed by this session.
5. **Prompt check** (`run_command` only). The cursor must sit right after a prompt symbol and a
   space (`$ `, `% `, `# `, `> `, `❯ ` or the oh-my-zsh default) with nothing to its right, or
   after cmd.exe's default `C:\path>` prompt (which has no trailing space), and
   the screen must stay unchanged for 0.3 s. If a command is still running, text is already
   typed, or a program is drawing (`Downloading... 45%`), the call is refused: keystrokes would
   otherwise land in the running program's stdin and be executed later at an unpredictable moment.
   This check only decides when it is safe to type; a command counts as finished when its
   exit-code marker comes back, not when a prompt is on screen.
6. **Echo check** (`run_command` only). The command is typed first and sent with Enter only
   after the echo has stopped changing; if it never settles, the line is cleared (ctrl-u) and nothing runs.
7. **Completeness check** (`run_command` and `run_on_host`). Only the unambiguous cases are
   refused before anything is typed: an unbalanced quote or escape, a trailing `|`, `&&`,
   `||`, `|&`, `<&`, `>>&`, `>&`, `&>` or `&>>`, and a `#` comment at the start of a word, which
   would swallow the exit-code marker. Everything else is left to the shell.
8. **Blocked tab.** A command that has not come back to its marker by `timeout`, or that is
   waiting for input, leaves the tab blocked. Every input tool refuses a blocked tab,
   including one blocked by another session, and only `send_key('ctrl-c')` is accepted. It
   unblocks only if the interrupt really returns the tab to a clean, unchanged prompt;
   otherwise it stays blocked. This, not a model of shell grammar, is what keeps the next
   command out of a continuation prompt or a program that is still running.

### sudo

`sudo=true` is two commands, not one.

1. **Validate.** `SUDO_PROMPT=<marker> sudo -v` runs on its own, where `<marker>` is random and
   belongs to that one call. When a line appears that **is** the marker, the server asks the bridge
   to type the password Termius has saved for that host, inside the renderer; the password is not
   read here and is not part of any return value.
2. **Run.** The command then goes through `sudo -n -- sh -c '<command>'`. `-n` cannot prompt, so
   nothing the command starts can be asked for a password at all.

Why the split: the marker is not a secret. `sudo -p <marker>` would put it in argv, where any
local account can read it off `ps` or `/proc/<pid>/cmdline`, and a program running under that sudo
could print the marker and be handed the password. `SUDO_PROMPT` lives in the environment of a
setuid binary, which other accounts cannot read, and validating first means none of the caller's
code is running at the moment the prompt is answered.

- The whole line must be the marker, not merely end with it, and a second marker line means sudo
  asked again.
- A rejected password is not typed again: the line is interrupted with ctrl-c and the call fails.
  Repeating it would spend login attempts on a password already known to be wrong, and
  `pam_faillock` locks the account at three. In `run_on_host`, a host that refused is skipped for
  the remaining rounds, matched on a case-folded label so `web-1` and `WEB-1` are one host.
- A host with no saved password is interrupted and reported, rather than left waiting at a prompt
  no one will answer.
- A prompt this server did not create is not answered and not left waiting either. If `sudoers`
  keeps PAM's own prompt (`passprompt_override` off) or a PAM module asks for something else (an
  OTP), the marker never appears; the line is interrupted and the call fails, so the next command
  cannot land in whatever was reading. Answer that host in Termius yourself.
- The command still runs through one `sh -c`, so the quoting rules are the same as without sudo.
  For anything longer than one line, use `run_script(sudo=true)`.

### Claims and session tags

The full agent identity is the pair `(client prefix, session_tag)`. The client prefix is
derived from the process environment (`TERMIUS_CLIENT`, else `CLAUDECODE` → `cc`,
`DSH_SESSION_ID` → `dsh`, else `agent`); the tag comes from the call. A claim gives one
such identity exclusive input rights on a tab. It exists because the per-call lock cannot
stop agent B from slipping a command between two calls of agent A (`cd /srv/app`, then
B's `cd /tmp`, then A's `rm -rf cache/`).

- The owner is the `(client prefix, session_tag)` recorded in the claim. A dsh caller and
  a cc caller using the same tag are still different identities, so they never share
  claims, tabs or automatic titles. One MCP process may serve several identities. A
  process restart does not lose ownership as long as the client prefix and tag stay the
  same.
- A claim ends when the owning identity calls `release_terminal`, or after 15 minutes
  without an input call (`TERMIUS_CLAIM_IDLE`, longer than the 600 s `run_command` limit).
- A `.opened` or `.claim` record written by an older version has no client-prefix field and
  belongs to no identity: every prefix treats it as an orphan (invisible, not reusable,
  not closable, not claimable). This is deliberate; the server never guesses a prefix.
- Without a tag a caller may only use one-shot temporary tabs: `run_command` / `run_script`
  open one, execute, and close it on success, failure or timeout; `run_on_host`,
  `put_file` and `get_file` use a temporary connection for `host=` and close it afterwards.
  Tools that need a persistent identity (`open_local_tab`, claim/release, read/send,
  `shell_info`, `reset_shell`, `rename_tab`, `close_tab`, `close_all`) are refused.
- `list_terminal_sessions(session_tag=...)` shows this identity's agent tabs plus the
  user's tabs (marked `user tab`); tabs belonging to another prefix or tag, temporary tabs,
  and legacy records without a client prefix are completely hidden. Without a tag it lists
  only user tabs and says that agent tabs cannot be identified.
- Reads are never restricted within the visible set. Only the owning identity can release.
  There is deliberately no tool to take over someone else's claim; a human can delete
  `<TERMIUS_LOCK_DIR>/<tab-id>.claim`.
- A temporary tab that cannot be closed (for example a dirty terminal) is never forced;
  the call returns `临时 tab <id> 未能关闭，原因 <reason>` and leaves it for inspection.
  User-opened tabs are never closed by an agent.

### Multiple windows

The server talks to exactly one Termius renderer. With several main windows, the tabs of the
others are invisible, and a name like `web-1` could exist in two windows. So:

| Situation | Behaviour |
|---|---|
| Exactly one main window | Normal operation |
| More than one main window | `claim_terminal`, `run_command`, `send_key`, `send_text` are refused with `Nothing was sent.`, even for a tab that was claimed earlier |
| More than one main window, read tools | `read_terminal` and `list_terminal_sessions` still work and append a `WARNING:` that the view is partial |
| Window choice | The window with the lexicographically smallest target URL, so repeated calls hit the same one |
| Settings window, Termius background process, other Electron apps on the port | Ignored and not counted; only targets under `file:///Applications/Termius.app/` with `type=primary` are used |
| Tab ids | Session ids are unique across windows, so claims and locks (keyed by tab id) cannot collide |
| Different agent sessions | Claims and locks live in a fixed directory shared by all server processes, independent of each session's `TMPDIR` |

Whether Termius can show several *primary* windows at once was not observed on 10.1.3 (only
one `type=primary` target appeared); the guard exists so that if it does, input fails closed.

## Output filtering and what is never returned

`bridge.js` is injected into the Termius renderer, where the Redux store holds decrypted
passwords and private keys. Every bridge function returns **whitelisted fields only**; host and
keychain entries are never passed through as objects. Tests assert that planted secrets in the
host, identity, SSH key, hardware key and known-host records do not appear in any output.

## Setup

> **中文完整安装说明（含 DSH 插件与 Claude Code 两处接线）：[docs/INSTALL.zh-CN.md](docs/INSTALL.zh-CN.md)**
>
> **Claude Code users:** install the plugin instead of wiring the server by hand —
> [plugins/claude-code/README.md](plugins/claude-code/README.md). It is published to npm as
> `cc-termius-mcp`; one install registers the `termius` MCP server and the
> `termius-remote-ops` skill, and the plugin builds its own venv on first start.
> DSH users get the same in [plugins/deepseek-harness](plugins/deepseek-harness/README.md).
>
> **中文版 README：[README.zh-CN.md](README.zh-CN.md)**
>
> 下面是最小步骤；中文文档额外覆盖了 DSH 的插件包配置、`TERMIUS_CLIENT` 身份、
> Claude Code 的工具权限放行（漏了会静默拒绝）、验证清单、升级与故障排查。

1. Start Termius with a debug port (see [SECURITY.md](SECURITY.md) first). It must be a **full
   restart** — a running instance ignores the flag, and a second launch just focuses the first:

   macOS:

   ```bash
   osascript -e 'quit app "Termius"'; sleep 2
   open -na Termius --args --remote-debugging-port=9222
   ```

   Windows (PowerShell):

   ```powershell
   Get-Process Termius -ErrorAction SilentlyContinue | Stop-Process -Force
   Start-Process "$env:LOCALAPPDATA\Programs\Termius\Termius.exe" `
     -ArgumentList '--remote-debugging-address=127.0.0.1','--remote-debugging-port=9222'
   ```

   Verify with `Invoke-RestMethod http://127.0.0.1:9222/json/version` (or `curl`). Close it by
   quitting and starting Termius normally.

2. Register the server in your MCP client. The script declares its dependencies inline (PEP 723,
   `requires-python >= 3.11`), so [uv](https://docs.astral.sh/uv/) installs them on first run:

   ```json
   {
     "mcpServers": {
       "termius": {
         "command": "uv",
         "args": ["run", "--quiet", "--script", "/path/to/server.py"],
         "autoApprove": ["list_hosts", "list_keychain", "list_terminal_sessions", "read_terminal", "shell_info"]
       }
     }
   }
   ```

   Without uv, use any Python >= 3.11 with `mcp==1.27.0` and `websockets==17.2` installed, and
   point the client straight at the interpreter (works for Claude Code's project-level
   `.mcp.json` too):

   ```json
   {
     "mcpServers": {
       "termius": {
         "command": "/path/to/venv/bin/python",
         "args": ["/path/to/server.py"]
       }
     }
   }
   ```

   Several clients can share one Termius at the same time. Ownership is per **(client
   prefix, session_tag)** identity, persisted in the tab's `.opened` marker, so clients
   with different prefixes using the same tag never reuse or close each other's tabs; each
   `close_tab` / `close_all` only reaches what its own identity opened. Records from older
   versions without a client prefix are treated as orphans. Without a tag, only the
   temporary/one-shot path is available (see Claims and session tags). Identities also
   survive a process restart, so a resumed client keeps its work tab.

   Auto-approve only the read tools. Leave `connect_host`, `open_local_tab`, `claim_terminal`,
   `release_terminal`, `rename_tab`, `close_tab`, `close_all`, `send_text`, `send_key`,
   `run_command`, `run_on_host`, `run_script`, `put_file`, `get_file` and `reset_shell` on
   manual approval so a human sees each command before it runs.

3. Open the tabs you want the agent to use in Termius. Prefer a tab of its own over one you are typing in.

### Skill (optional)

`skills/termius-remote-ops/SKILL.md` is a ready-to-copy skill for an agent that drives this
server: which tool to reach for, how identities and tab titles work, what file transfer
guarantees and what it does not, and the conventions around local terminals. It is written to
work unchanged under both DeepSeek Harness and Claude Code — the three places that genuinely
differ (file tools, shell tool, tab prefix) are named in a table at the top.

Install it by copying the single file where your client looks for skills:

| Client | Path |
| --- | --- |
| Claude Code | nothing to copy when you install the Claude Code plugin below — it ships and discovers the skill itself; copy to `~/.claude/skills/termius-remote-ops/SKILL.md` only when you wire the server up by hand |
| DeepSeek Harness | nothing to copy when you install the DSH plugin bundle below — it registers the skill itself; copy to `~/.dsh/skills/termius-remote-ops/SKILL.md` only when you wire the server up by hand |

The Claude Code and DeepSeek Harness plugins also ship the convention as a short, always-on
policy (`POLICY.md`) injected at session start — installing either plugin is enough, and no
`AGENTS.md` is required.

Nothing in the server reads this file. It is prompt material for the agent, not configuration —
edit or drop it freely, and copy it to as many machines as you like.

### Claude Code plugin

`plugins/claude-code/` is a Claude Code plugin that does the whole wiring in one install: its
`.mcp.json` registers the `termius` MCP server, `skills/termius-remote-ops/` ships the skill,
and a launcher builds the Python runtime (venv + `mcp` + `websockets`) on first start. The
plugin is published to npm as `cc-termius-mcp`.

```
/plugin marketplace add wuzhengmao/termius-mcp
/plugin install termius-mcp@termius-mcp
```

The venv lives at `~/.claude/termius-mcp/.venv`; bootstrap logs go to
`~/.claude/termius-mcp/logs/launch.log`. See
[plugins/claude-code/README.md](plugins/claude-code/README.md) for requirements, the bootstrap
flow and troubleshooting.

### DeepSeek Harness plugin bundle

`plugins/deepseek-harness/` is a DSH plugin bundle that does the whole wiring in one install: it
registers the `termius` MCP server, registers the `termius-remote-ops` skill, and provisions the
Python runtime (venv + `mcp` + `websockets`) on first start — no manual `mcpServers` entry, no
copying `SKILL.md`, no venv to build by hand.

```bash
dsh plugin add dsh-termius-mcp
```

> With no version suffix this installs the latest published release; append `@<version>` to pin
> one. The package is published on the public npm registry. If your npm points at a mirror (for
> example Tencent's) that has not synced the latest release yet, use the official registry for
> this one command:
>
> ```bash
> dsh plugin add dsh-termius-mcp --registry=https://registry.npmjs.org
> ```

The published package carries `runtime/server.py` and `runtime/bridge.js`, generated at pack
time from the repository root; bootstrap logs go to `<DSH_HOME>/logs/termius-mcp.log`. See
[plugins/deepseek-harness/README.md](plugins/deepseek-harness/README.md) for requirements, the
bootstrap flow and troubleshooting.

Maintainers publish both plugin packages to npm. Pushing a `v<MCP-version>` tag triggers
the repository's `Publish to npm` GitHub Action (`.github/workflows/publish.yml`), where
the version is `server.py`'s `__version__`; one tag publishes both packages, each at its
own `package.json` version. The same workflow keeps a manual `workflow_dispatch` fallback
whose `package` input selects `claude-code`, `deepseek-harness` or `both` (single-package
releases); every job runs `npm run verify` before publishing. The step-by-step
instructions are in the "Publishing" section of
[plugins/deepseek-harness/README.md](plugins/deepseek-harness/README.md) and
[plugins/claude-code/README.md](plugins/claude-code/README.md).

### Configuration

| Variable | Default | Meaning |
|---|---|---|
| `TERMIUS_CDP_PORT` | `9222` | Debug port |
| `TERMIUS_LOCK_DIR` | `/tmp/termius-mcp-locks-<uid>`, or `%LOCALAPPDATA%\termius-mcp\locks` on Windows | Claim and lock files; keep it identical for all agent sessions |
| `TERMIUS_FILE_DIR` | `/tmp/termius-mcp-files-<uid>`, or `%LOCALAPPDATA%\termius-mcp\files` on Windows | Where `get_file` writes downloads (directory 0700, files 0600) |
| `TERMIUS_LOCK_WAIT` | `5` | Seconds to wait for the per-tab call lock |
| `TERMIUS_SETTLE` | `0.3` | Seconds the screen must stay unchanged before `run_command` types |
| `TERMIUS_SHELL_PROBE_TIMEOUT` | `12` | Seconds the one-time shell-identification probe may take before the tab is called unrecognized |
| `TERMIUS_CLAIM_IDLE` | `900` | Seconds without an input call before a claim expires |
| `TERMIUS_HOSTKEY` | `add` | `connect_host` and a first-time host-key prompt: `add` presses "Add and continue", `once` presses "Continue", `ask` presses nothing. A changed key is never accepted |
| `TERMIUS_CONNECT_ALLOW` | unset | Comma-separated host labels `connect_host` may open; unset allows every saved host |
| `TERMIUS_CLIENT` | unset | Prefix this server stamps on the tabs it opens, overriding the automatic one (see [Tab titles](#tab-titles)) |
| `TERMIUS_TMUX` | `auto` | Automatic tmux probing and attaching. `off` (also `0`/`no`/`false`/`disable`/`disabled`) keeps every tab in plain mode |
| `TERMIUS_TMUX_EARLY_DASH` | `1` | Create the work window and its dashboard as soon as a tab enters tmux. `off` restores on-demand creation by the first `progress` |
| `TERMIUS_TMUX_DASH_IDLE` | `1800` | Seconds without a `progress` rewrite before the render loop stops and hands the pane back; `0`/`off` disables the self-stop, and `30m` / `1h` are accepted |

#### Tab titles

A tab this server opens is named `<prefix>-<session_tag>`, so the user can tell at a glance
which agent is typing. The prefix comes from the environment of the MCP process:

1. `TERMIUS_CLIENT`, when the host that launches the server sets it. This is the only
   dependable signal, because some hosts scrub their own variables from the child: DSH
   drops **every** `DSH_*` variable, so `DSH_SESSION_ID` never arrives and tabs would
   otherwise fall back to `agent-`. Its `cordis.patch.yml` sets `TERMIUS_CLIENT: dsh`.
2. `CLAUDECODE`, meaning a bare Claude Code launch (checked first because DSH starts
   Claude Code as a child, which inherits both sets of variables).
3. `DSH_SESSION_ID`, when the harness does pass it through.
4. Otherwise `agent-`.

The title carries the **caller's tag**, never the process id: two clients with different
prefixes passing the same tag get `dsh-default-workspace` and `cc-default-workspace`, which
are distinct tabs one glance apart. A caller that passes no tag keeps the older
process-identity title `<prefix>-<short id>`, where the short id is the first eight
alphanumerics of the client session id - `session-` is stripped first - or of this process's
own token when no session id is visible. Further tabs of one identity get `-2`/`-3`, and a
remote tab appends the host slug: `dsh-a8e82b1e-192.0.2.10`. A reused tab is never renamed.

One exception: a tab that has successfully attached to tmux is renamed once to `tmux` /
`tmux <address>`, because from then on the tab belongs to a scope rather than to one identity
and has to be discoverable by the others (see **Sharing one tab across clients**). The
`<prefix>-<session_tag>` name moves to the tmux work window inside it.

## Tests

```bash
# Python: tools, claims, locks, multi-window guard (fake Termius, no GUI needed)
uv run --with pytest --with mcp==1.27.0 --with websockets==17.2 python -m pytest tests -q

# JavaScript: bridge.js against a fake React/xterm tree
node --test tests/

# Manual, against a real Termius; types echo commands into a LOCAL tab only
uv run --script tests/smoke_live.py "Local Terminal"
```

| Suite | Covers |
|---|---|
| `tests/test_filters.py` | ANSI stripping, blank-run collapsing, head/tail capping, prompt and cursor-position detection, key table |
| `tests/test_claims_and_locks.py` | Claim ownership, dead owner, idle expiry, corrupt claim file, cross-process lock, lock released on crash, lock directory permissions |
| `tests/test_tools.py` | Every input tool refused without a claim and nothing typed; target resolution and the capped wrong-id hint; `run_command` returning the exit code without the command text, a per-call marker, output that prints a marker-shaped line, the unambiguous incomplete commands refused before anything is typed, a command that does not finish blocking the tab and only a ctrl-c that restores a clean prompt unblocking it, continuation prompts not read as idle shells, a comment that swallows the marker refused, a stalled progress line not mistaken for completion; sudo validated in a command of its own with the marker out of argv, a prompt that merely ends with the marker left alone, a rejected password not retyped, a host with no saved password interrupted, and the password absent from everything the server typed or returned; claim not stolen when a command outlives its claim |
| `tests/test_connect.py` | `connect_host`: reuses a tab this session opened itself (registry), never a human-opened tab, another session's tab or one claimed elsewhere, `list_terminal_sessions` shows who opened a tab, `new_tab` always opens, opens and claims only the new tab, unknown/duplicate labels and allow-list refused before anything opens, dry run opens nothing, several windows refused, no-new-tab / ambiguous tabs not claimed, a tab opened earlier by a human never taken; the host probe across four shells and three release files; a failed connect classified per layer, and an empty tab read as dropped packets rather than sent to `read_terminal` |
| `tests/test_run_on_host.py` | One call covering several hosts in order and never in parallel, one host failing without stopping the rest, a blocked tab failing only its own host, tabs reused on a second round, `repeat`/`interval` rounds and their single sleep, `keep` leaving claims in place, a claim the caller already held not released, a host that refused sudo skipped for the remaining rounds |
| `tests/test_files.py` | `put_file` / `get_file` / `run_script` against a tab whose commands really run through `/bin/sh`, exit-code suffix included: a payload with quotes, `$VAR`, backticks, CJK and emoji returned byte for byte, md5 compared on both sides with a `command -v md5sum` branch, a same-length corruption and a truncated download refused, a growing log still checksumming, destination and staging file created 0600 and an explicit `mode` still applied, nothing left in `/tmp` when an upload fails, a step with no exit code treated as a failure, newlines refused in every parameter |
| `tests/test_hygiene.py` | Markers written 0600 by an atomic write, markers of vanished tabs swept, a `.lock` someone still holds never deleted, a live session's claim never collected and a dead owner's still collected, nothing swept at all while a second Termius window hides part of the tab list, `claims.mutex` and `connect.lock` untouched |
| `tests/test_multi_window.py` | Window counting and selection, input/claims refused with several windows, partial-view warning on reads |
| `tests/bridge.test.js` | No secrets in `hosts`/`keychain`/`sessions`; pool lookup for unmounted tabs; no cross-tab delivery; wide-character row joining; cursor-position text for prompt detection; `connectHost` resolves a unique saved host, never opens a new window, never returns host data; `typeHostPassword` types the vault password into the tab and returns neither the password nor its length, reports a host that has none, and never takes the password or the identity of a different saved host that shares a label and address |
| `tests/smoke_live.py` | End-to-end on a real local tab (12 checks, including a running progress line) |

Known limits that tests cannot remove (a REPL parked at `> ` looks like a prompt) are listed in
[SECURITY.md](SECURITY.md#limits-that-remain).

## How it works

`server.py` connects to Termius' renderer over the Chrome DevTools Protocol and injects
`bridge.js` (re-injected when its content hash changes). The bridge reads hosts and tabs from
the app's Redux store and finds each terminal through Termius' mediator pool
(`singletons.mediatorPool.mediatorMap`, keyed by session id, present whether or not the tab is on
screen), falling back to scanning mounted `.xterm` elements. It reads with `buffer.active.getLine()`
and types with `terminal.input()`; neither needs the tab to be visible.

### Why file transfer opens no second connection

`put_file` and `get_file` do not start their own SSH client and do not go through the terminal.
Termius' connection object exposes `sftp()` and `shell()` as siblings on the same `ssh2` client, so
the SFTP subsystem is opened as a new channel on the connection the tab is already holding. Three
things follow from that, and they are the reason the implementation looks the way it does:

- **Credentials are never touched.** The session is already authenticated; the SFTP channel inherits
  it. That is what makes `put_file` work on the 59 saved hosts that only have a password — a local
  `scp` cannot use those, and this server never reads or returns a password.
- **The terminal stays silent.** A separate channel means no bytes pass through the shell, so a
  5 MB upload produces exactly the same screen as a 5-byte one. `run_script` on a POSIX host is
  the exception: its script still goes in through the terminal and keeps the 256 KB cap. On a
  local PowerShell tab it is written to a file on this machine and run from there, so the
  script's text never reaches the terminal either.
- **The connection has to be alive.** The channel lives on the tab's connection, so the tab must
  still be connected; the bridge checks that the connection is in the SSH client pool and refuses a
  local terminal rather than failing obscurely.

The bridge closes only the SFTP channel (`c.fs.close()`) and never the client (`c.end()` would drop
the tab's SSH session). File bytes do not travel over CDP either: `content` is written to a
`0600` staging file and the renderer is given a path, so the DevTools channel only carries paths,
sizes and md5s.
