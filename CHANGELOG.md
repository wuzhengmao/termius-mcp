# Changelog

## 0.5.28 - 2026-12-18

### Fixed
- **A second work window no longer gets its own dashboard, and `progress` always
  updates the one dashboard the client has.** Opening another `session_tag` in the
  same tmux session used to leave two panels showing two different pictures of the
  same job, and a progress update could land in the window the user was not looking
  at. The work windows are now ordered canonically -- the window named exactly
  `<prefix>-<tag>` first, then by window index -- and `_tmux_dash_repairs` keeps at
  most one live dashboard per identity: a dashboard sitting in a later window is
  moved back when the first window can host it, otherwise it is left in place but
  never duplicated, and every extra live dashboard is reset to an ordinary shell
  (state cleared, `@agent_dash` and its version unset). The reset deliberately skips
  `select-pane`, so clearing a leftover panel never moves the user's focus inside a
  window.
- **A new work window starts with tasks, not with a panel.** `_tmux_configure` asks
  the session whether a dashboard already exists (`kc_hasdash`) and skips both the
  new-window dashboard and the early single-pane promotion when one is found; the
  allocation, split and batch paths consult `_tmux_has_dashboard()` and give the
  first pane to a task instead. A borrowed dashboard is never duplicated either.
- `progress`, `_dash_action_for_tab`, `_tmux_record_dashboard`, `tmux_status` and
  `_stop_one_dashboard` resolve the panel through `_tmux_find_dashboard()`, which
  returns only the canonical one, so a stale panel in a secondary window can no
  longer receive updates or be mistaken for the live one.
- `tmux_status` now reports `dashboard-window` / `dashboard-pane` in its header,
  marks every work window `[dashboard]` or `[no dashboard]`, and says how many
  windows belong to other clients and are therefore not in this view.

## 0.5.27 - 2026-12-17

### Fixed
- **The tmux gate memory now distinguishes "the user said no" from "nobody answered"
  and from "the upgrade failed".** A declined upgrade is still remembered for 24 hours
  (new records write `result=declined` instead of `cancelled`), but a countdown that ran
  out, or an install that raised or still probed below the minimum, is remembered for
  30 minutes only -- the first ask the user never saw no longer silences the gate for a
  full day. Older records (`cancelled`, or any `result` outside the contract) keep the
  24-hour window: the old format cannot tell a refusal from a timeout, and an unknown
  value must not turn into repeated asks. `TERMIUS_TMUX_ASK_TTL` (default 86400) and
  `TERMIUS_TMUX_RETRY_TTL` (default 1800) override the two windows; values below 1 and
  non-numeric values fall back to the defaults.
- **A suppressed ask is now visible.** When `auto` mode skips the ask because a
  decision is on disk, the fallback text says the host was not asked (`未询问`), prints
  the recorded `decision` / `result`, gives the remaining suppression time in minutes
  or hours, and names the absolute `.tmuxdecision` path -- deleting that file is the one
  way to lift the suppression without restarting the server. A host without tmux
  (`missing`) now has its note delivered through the same per-tab broadcast as an old
  version, and the tab dedupe records whether it announced a version verdict or a
  suppression, so a suppression note is not swallowed by an earlier plain note on the
  same tab.
- `tmux_status`'s `gate-decision:` line reports the window actually in force:
  `24h 内不再询问` for refusals and successful installs, `30 分钟内不再询问` for
  timeouts and failed installs.
- **The suppression explanation is only printed when the record is really why the ask
  was skipped.** A host that cannot be asked for an environmental reason -- a shell
  that is not bash/zsh, a tab that is not at a prompt, a tab already carried by another
  tmux client, or a failed screen read -- keeps the plain gate note and is no longer
  told to delete a decision file that would change nothing. `_tmux_gate_ask` now
  returns a distinct `{"decision": None, "suppressed": <record>}` marker after the
  environment checks pass, and `_tmux_enter_mode` builds the explanation only from that
  marker. `off` still never explains a suppression and `always` still asks at once.
- **The ask prompt no longer promises a blanket 24-hour memory.** Its last line now
  reads `明确拒绝记 24 小时，无人应答或失败只记 30 分钟` (both numbers rendered from
  `TERMIUS_TMUX_ASK_TTL` / `TERMIUS_TMUX_RETRY_TTL`), so the countdown no longer
  misstates how long a timeout or a failed install stays quiet.

### Changed
- Both plugin packages now list `tests/transfer-progress.test.mjs` in their `npm test`
  manifest. The file existed and passed locally, but the release gate never ran it, so
  `npm run verify` in CI was checking one fewer suite than the tests directory holds --
  the same class of gap `tool-timeout.test.mjs` had before 0.5.23.
- Install docs no longer pin `dsh-termius-mcp@0.3.9`. All eight places across
  `README.md`, `README.zh-CN.md`, `docs/INSTALL.zh-CN.md` and
  `plugins/deepseek-harness/README.md` now run `dsh plugin add dsh-termius-mcp`, which
  installs the latest published release, and each note says how to append `@<version>`
  to pin one instead. That hard-coded pin predated more than a dozen releases, so every
  reader who copied it was sent to an obsolete version.
- Plugin package versions bumped to `dsh-termius-mcp@0.3.29` and `cc-termius-mcp@0.2.30`
  with no change to the MCP server itself (`__version__` stays `0.5.27`). The reason is
  narrow: npm releases are immutable, so the corrected install command can only reach
  people through a new package, and the DSH plugin detail page renders the README shipped
  inside the installed package. This leaves two package releases mapped to one MCP release
  -- to tell which MCP build you are actually running, read the `[server <version>]` line
  at the top of any tool result rather than the package version.

## 0.5.26 - 2026-12-17

### Added
- **`job_output` answers "how fast and how long" for `put_file` / `get_file` jobs on
  the first poll.** A background sampler records (time, bytes) points from the moment
  the transfer starts, so the caller does not have to poll twice and keep the previous
  number itself. The progress line is followed by
  `速度：当前 2.21 MB/s，平均 2.19 MB/s；剩余约 19 秒`; a finished job keeps its
  transfer-segment average speed and the job's total time, so the throughput of a past
  transfer is still visible.
- A stalled transfer reads as stalled: when the counter stops growing the line says
  `当前 0 B/s（停滞）` and that the remaining time cannot be estimated, instead of
  leaving a frozen percentage with no explanation.

### Changed
- **Upload progress no longer stats the remote file while the write stream is live.**
  `bridge.js` counts the bytes `pipeLocalToSftp` has read from the local stream
  (`transferStat`, a plain variable read), and the sampler polls that counter over one
  long-lived CDP connection. No extra SFTP request is added to the connection that is
  carrying the file, so sampling cannot disturb the transfer. Downloads read the local
  part file and never touch CDP.
- `job_output` reads that sample cache instead of opening a CDP connection per poll, so
  polling a transfer got cheaper rather than slower. If sampling is unavailable
  (Termius closed or reconnecting), it degrades to the old one-shot stat and says that
  this poll has no speed, instead of failing.
- The sampler task is cancelled when its job finishes, fails, or is evicted; none is
  left running behind a finished job.
- **Upload progress counters are keyed per transfer, not per tab.** A tmux-hosted tab
  does not hold the tab lock for the whole call, so two `put_file` calls can run on the
  same connection; each job's id now selects its own counter, so concurrent transfers
  on one tab report their own bytes instead of overwriting each other. Callers that do
  not pass a key keep the old tab-id keying.
- **The finished-transfer line now separates its two time scales.** It reads
  `传输段平均 … MB/s（N 字节 ÷ T 秒）；作业总耗时 … 秒（从创建作业算起，含建连与校验）`.
  The rate divides out exactly from the byte count and seconds printed beside it, and
  the longer job lifetime is labelled as a different span instead of sitting next to the
  rate as if it were the denominator. The in-progress speed and ETA are unchanged.

## 0.5.25 - 2026-12-17

### Fixed
- **`install_tmux` and `connect_host` still held the `session_tag` lock while they
  waited.** 0.5.24 released it before a command runs, but these two spend minutes
  *before* that point -- a source build of tmux, or a host connect with its prompt wait,
  probe and tmux attach. Every other call of the same tag answered `session_tag ... is
  busy with another call` for the whole time, another tab's call and read-only tools
  included. The lock now covers only resolving, creating and claiming the tab: the
  install runs under that tab's own lock, and connects serialise per saved host, so two
  different hosts connect in parallel while the same host still never opens two tabs.
- `close_after=true` could close a tab a concurrent call had just reused: this call
  released its claim and only then closed the tab. It now leaves such a tab open and
  says so (`skipped closing: ... claimed by ...`).
- `tmux_status` listed only this identity's windows, so with several clients in one
  shared `agent` session the others looked deleted. It now reports how many windows
  belong to other clients and how to list the whole session.
- `open_local_tab` never re-probed tmux when it reused a plain tab, so a host that had
  tmux installed afterwards stayed plain for the rest of the session. The conclusion is
  now cached for `TERMIUS_TMUX_PLAIN_TTL` (default 600 s) and re-probed once it is
  missing or stale; a tab already carried by tmux, and a shared tab, are still never
  re-probed.

## 0.5.24 - 2026-12-17

### Fixed
- **A long call handed over to a background job still held the `session_tag` lock for
  its whole duration.** Every other execution tool of the same tag answered
  `session_tag '<tag>' is busy with another call; nothing was sent` until the job
  finished, so a background job bought parallelism across tags but none within one tag.
  The lock now covers only what it was designed for — resolving, creating and claiming
  the tab — and is released before the command is dispatched: `run_on_host`,
  `_run_one_host` and `run_script` in tmux mode no longer hold it while the command
  runs. A plain (non-tmux) tab still runs under the lock, because one screen cannot take
  concurrent input.
- `_tmux_exec` now names the failure when the tab disappeared between the claim and the
  dispatch (closed, or a Termius reconnect changed its id) instead of typing into
  whatever tab happens to be there: `tab <name> (<id>) 已不可用 …`.

## 0.5.23 - 2026-12-16

### Added
- **Long tool calls no longer outlive the MCP client timeout.** `run_command`,
  `run_bash`, `run_script`, `run_on_host`, `put_file`, `get_file` and `install_tmux`
  now block for at most `TERMIUS_TOOL_WAIT_SECONDS` (default 45 s, capped at 100 s).
  A call still running then returns `status=running job=<id>` immediately and keeps
  working in the background. The new `job_output(job=...)` tool returns only the
  output since the previous poll, `finished=yes/no`, the final `exit=N`, and for
  transfers the bytes transferred / total / percentage.
- The timeout budget now lives in one tracked `limits.json`, shared by the JS loader
  and the Python server: a source copy at the repository root plus a synced copy in
  each plugin package.

### Fixed
- **`limits.json` lived under the gitignored `runtime/` directory**, so a fresh git
  checkout had neither a loadable JS module nor a startable Python server. The file is
  now a tracked source file at the repository root, synced into both plugin packages by
  `sync-runtime.mjs`; the loaders try package root, the old runtime location and the
  repository root in order and skip a missing candidate instead of failing.
- **The Claude Code plugin's runtime copy was stale** and did not contain `job_output`
  or the background-job logic; both packages are synced from the same `server.py` again.

### Tests
- `tests/test_tool_jobs.py`: limits fallback when one candidate is missing, an explicit
  error listing every candidate, the repository/package copies exist, `limits.json` is
  not gitignored, and the candidates cover both plugin packages.
- `plugins/*/tests`: limits source/copy equality, missing-candidate fallback, and the
  Claude Code runtime containing `job_output` / `_dispatch_job` / `_read_limits`.

## 0.5.22 - 2026-12-16

### Fixed
- **A finished tmux upgrade could be reported as a failed one.** The installer compiles
  tmux into `/usr/local/bin` and then verifies it by running `tmux -V` again. In a tab
  shell that had already run `tmux` before the upgrade, bash had cached the *old* path
  (`/usr/bin/tmux`), and changing the filesystem does not invalidate that cache — so the
  fresh 3.8a binary sat in place while the verification read 2.9a and the tool gave up
  with "stuck at install-time version check". Reproduced on 10.168.11.40 (Kylin V10,
  aarch64, tmux 2.9a → 3.8a): every install layer succeeded, `tmux -V` still said 2.9a,
  and `hash -r` immediately turned it into 3.8a. The probe script now clears the command
  hash table first, and the installer's own version reader does the same so a package
  manager swapping the binary mid-run is not masked by a stale entry either. After the
  fix the same host attaches in tmux mode on reconnect and the gate reports 3.8a.

### Tests
- `tests/test_tmux.py::test_the_probe_sees_an_upgrade_that_landed_ahead_on_the_path`:
  reproduces the real shape of the bug in a persistent shell — cache the old path, then
  drop the new binary into a directory that is already earlier on `PATH` without
  touching `PATH`, and require the probe to report the new version. Verified to fail
  without the fix (`v=tmux_2.9a`) and pass with it (`v=tmux_3.8a`), so it pins the
  behaviour instead of the source text.
- `tests/test_tmux.py::test_the_install_result_names_the_version_once`: the probe result
  already carries a `tmux ` prefix, so the success line printed "tmux tmux 3.8a" on the
  first real upgrade after the fix above.

## 0.5.21 - 2026-12-16

### Fixed
- **Every out-of-band command waited out the whole watchdog deadline.** The host-side
  watchdog added in 0.5.19 runs as a background subshell, and that subshell inherited
  the stdout pipe this process reads: `communicate()` could not reach EOF until the
  watchdog had finished sleeping. A plain `echo hi` took 9.09 seconds instead of 0.05,
  so every tmux command overran the 8-second out-of-band timeout, the channel degraded
  to the screen path, and an SSH tab could end up neither attaching tmux nor reporting
  why. The watchdog now sends its own stdout and stderr to `/dev/null`; it never
  produced output worth capturing. Same machine, same script: 9.089s → 0.053s. The
  `||` fallback in the same subshell could also spawn a second `sleep` still holding
  the pipe after a TERM, which this redirect covers as well.

### Tests
- `tests/test_tmux_oob_timeout.py::test_a_normal_exit_does_not_wait_for_the_watchdog_deadline`:
  a command that finishes on its own must return well before its deadline, so any
  future change that lets the watchdog hold the pipe fails here rather than on a live
  host.

## 0.5.20 - 2026-12-16

### Fixed
- **A degraded out-of-band channel now says what actually went wrong.** Every tmux
  failure used to surface as one fixed phrase — "the out-of-band channel is
  unavailable" — that threw away the real reason: callers passed a plain string, the
  host's own error text was overwritten by a hardcoded sentence, and nothing said
  which tmux command was involved or which tab was addressed. A failure now carries a
  diagnosis: a category (`no-channel` / `no-tool` / `timeout` / `remote-error` /
  `unparsable` / `unknown`), the tmux subcommands of the script that ran, the host's
  raw output collapsed onto one line, and the target identity (local vs SSH, WSL or
  not, session name, socket). A free-text exception raised the old way is still
  quoted verbatim rather than replaced.
- **One diagnosis, one wording.** The note appended to tool results, the structured
  `degraded_reason`, the dashboard skip message and the `tmux_status` footer all
  render from the same object, so they can no longer disagree about what happened.
- **State records written before the upgrade are backfilled.** A stored failure that
  has `ok=false` but no reason used to produce an empty "unavailable" note; the retry
  window now writes a readable diagnosis into the record instead.

### Changed
- The degradation phrase is now "带外通道已降级为屏幕通道：…" (was "带外通道不可用，本次已
  降级为屏幕通道"), and the reason budget is a single `OOB_DIAG_LIMIT = 200` instead of
  a mix of 100/120/200 truncations. The rendered reason stays one scannable sentence:
  category and command are always kept, the target is dropped first when it does not
  fit, then the raw output is shortened.
- `tmux_status` appends the diagnosis to its normal output as well as to its error
  path, so reading the status is enough to see why the channel is down.

### Tests
- `tests/test_tmux_oob_diagnosis.py`: 12 cases, at least one per category, asserting
  the command keyword, the distinguishing wording, the preserved raw text and the
  length ceiling, plus text/structured equality and the old free-text path.

## 0.5.19 - 2026-12-16

### Fixed
- **The out-of-band tmux channel can no longer hang a tab indefinitely.** Every
  tmux primitive used to wait for the SSH exec channel (or the local subprocess)
  to finish on its own, so a host whose tmux server is stale or wedged turned
  `install_tmux` into an unbounded wait: the pane stayed blocked for minutes and
  nothing was able to interrupt it. The command is now wrapped on the host — it
  runs in its own process group, a host-side watchdog waits a bounded number of
  seconds, and on expiry the group is terminated and the run reports a timeout
  marker instead of silence. The Python side turns that marker into a normal
  "timed out, terminated on the host" failure rather than a hang, and the local
  path additionally starts the child in a new session and kills its process
  group when the transport gives up.
- **The watchdog's group kill is gated on a leader check.** Before signalling a
  negative pid it confirms that the target really is the process-group leader
  (`ps -o pgid=` compared with the pid), so an unrelated group sharing the pid
  space is never touched; the per-pid TERM/KILL fallback is unchanged.
- **`install_tmux` cleans up stale tmux processes before replacing the binary.**
  The layered installer gained a stage 0 that terminates tmux servers and clients
  belonging to the executing identity (and, under sudo, to the pre-sudo user) and
  removes their leftover sockets — an abandoned server keeps answering on the old
  binary, which is what makes a post-upgrade `open terminal failed: not a
  terminal` impossible to explain. A server that is an ancestor of the installer
  (the very session the install is running inside) is skipped together with that
  identity's clients and sockets, and reported, so cleanup can never sever the
  install itself. Offline package paths run the same cleanup first. Every failure
  mode here — no `/proc` and no `ps`, an undeliverable script — degrades to a
  warning in the result summary and never blocks the install.

## 0.5.18 - 2026-12-16

### Changed
- **The installer's version parser now exists exactly once, and its behaviour is
  pinned by tests.** The generated script used to contain two `vnum()` definitions
  (the first kept only two version segments, the second supported three); the later
  one happened to win, so it worked, but deleting or reordering them could have made
  `2.1.12` and `2.1.13` compare equal and silently stop dependency upgrades. There is
  now a single three-segment implementation, `vok()` compares through the same
  `vge()` helper (so three-segment tmux versions are handled too), and tests assert
  the single definition plus the exact parsing of `2.1.13-stable`, `6.5`, `3.8a`,
  `next-3.4` and similar inputs.

## 0.5.17 - 2026-12-16

### Changed
- **The tmux source build follows the latest stable release, 3.8a** (published
  2026-12-09). Hosts that need a source build now get tmux 3.8a instead of 3.8; the
  download URL and SHA-256 are updated together, and the `>= 3.0` acceptance gate is
  unchanged.
- **Existing libevent / ncurses are judged by version, not just by the presence of a
  header.** Both the system and the install prefix are probed; if libevent is below
  2.1.13-stable or ncurses is below 6.5, the installer rebuilds it into the prefix and
  re-verifies the installed version. A version that cannot be read is treated as
  "unusable", so the installer compiles once rather than wrongly trusting an old copy.
  Re-running after the upgrade detects 2.1.13-stable / 6.5 and skips the rebuild.

## 0.5.16 - 2026-12-16

### Changed
- **`install_tmux` no longer goes silent while it works.** Source downloads show
  downloaded/total bytes, percent and speed, and a mirror switch or retry is called out;
  extraction prints one line; configure/make print compile-unit summaries (`CC foo.o`,
  `CCLD tmux`) instead of thousands of raw command lines, with a heartbeat every ~10
  seconds (component + elapsed) whenever a build is quiet. Each stage reports its elapsed
  time, and `KC_TMUX_VERBOSE=1` brings back the full raw build log.
- **The source build now targets the current stable releases:** tmux 3.8, libevent
  2.1.13-stable and ncurses 6.5 (was 3.3a / 2.1.12-stable / 6.4). The `>= 3.0` gate, the
  SHA-256 checks and the existing `KC_TMUX_*` overrides are unchanged.
- **The source tarballs are cached on the machine running the MCP server and delivered
  over SFTP**, so a target with no outside network still installs. The cache is visible
  and reusable (`%LOCALAPPDATA%\termius-mcp\tmux-src`, `~/Library/Caches/termius-mcp/tmux-src`
  or `~/.cache/termius-mcp/tmux-src`; `KC_TMUX_CACHE_DIR` redirects it, deleting the
  directory clears it). Delivery and download progress both appear in the target tab;
  when this machine cannot fetch a package either, the target falls back to downloading
  for itself exactly as before.

## 0.5.15 - 2026-12-15

### Changed
- **`install_tmux` now really gets a host to tmux >= 3.0 instead of trusting an
  installer's exit code.** On a distro whose repository only carries 2.9 (Kylin V10 and
  other LTS images), the old default — the awslabs script, which insists on `>= 3.3` and
  only knows apt/yum/dnf/brew — exited non-zero or left the old binary in place, and the
  tab stayed in plain mode. The new default is a POSIX-sh layered installer delivered as
  one base64 line, run through the saved Termius password with `sudo`:
  1. the distro package manager (apt-get / dnf / yum / zypper / apk / pacman / brew),
  2. the build dependencies (`gcc` `make` `pkg-config` `bison` `flex` `curl` plus `-dev`
     header packages where the manager knows them),
  3. tmux 3.3a built from source into `/usr/local`, compiling libevent 2.1.12-stable
     and/or ncurses 6.4 as well when the distro has no usable development headers
     (probed by an actual compile-and-link test, not by looking for a file).

  **Every layer re-probes the real `tmux -V`, and only a probed version `>= 3.0` counts as
  success.** An installer that exits 0 while the host still runs 2.9 is reported as a
  failure that names the stage it stopped at and what to do next, so "the package manager
  said fine" can never be mistaken for "tmux works". When the compiled binary lands
  somewhere the shell's `PATH` does not pick up, it is symlinked over the old one.
  Sources are fetched directly first and through `KC_TMUX_MIRROR`
  (default `https://ghproxy.net/`; set it empty to disable) only when the direct request
  fails; `KC_TMUX_SRC_DIR` lets an offline host be fed `tmux.tar.gz` /
  `libevent.tar.gz` / `ncurses.tar.gz` instead of downloading, and a SHA-256 mismatch
  deletes the file and fails the stage. `KC_TMUX_PREFIX` and `KC_TMUX_BUILD_DIR` move the
  install prefix (default `/usr/local`) and the build directory.
  `package_path` / `package_url` still install an offline package and are now held to the
  same `>= 3.0` check afterwards rather than being reported as success on exit 0.
  The ncurses build passes `--without-cxx --without-cxx-binding`: tmux only needs the C
  interface, and the C++ bindings in 6.4 do not compile with GCC 15
  (`redefinition of '__is_integral_helper<unsigned char>'`), which used to fail the whole
  ncurses stage on new distros.
- **The failure text is a stage summary, not a log tail.** The result lists each stage with
  its verdict and the one next step that applies (network blocked, no compiler, no sudo,
  mirror needed, offline bundle), and the per-stage build output is kept on the host under
  the build directory (`KC_TMUX_BUILD_DIR`, default `/tmp/kc-tmux-build`) for a deeper look.

## 0.5.14 - 2026-12-15

### Changed
- **The tmux version-gate question is now asked inside the tab, with a countdown, and
  the window is brought to that tab first.** A host whose `tmux` is missing or older
  than the required version used to get a plain text note that scrolled away; it now
  gets a live prompt in the tab: the verdict first, then one line the user can type or
  paste, then an in-place countdown. Only `y` upgrades or installs — Enter, any other
  input, or the countdown running out cancels and keeps plain mode, so nothing is
  installed without a deliberate yes. The prompt is a real interactive read
  (`read -t 1` inside a subshell), not a fixed sleep, so an answer is acted on
  immediately. The decision is remembered per host for 24 hours in
  `LOCK_DIR/<host>.tmuxdecision` (keyed by address, or `local` for local tabs), so a
  new tab, a different `session_tag` or a temporary connection does not re-ask.
  `TERMIUS_TMUX_ASK=always` re-asks on the next attempt, `off` stops asking entirely,
  and `TERMIUS_TMUX_ASK_SECONDS` changes the countdown (default 60).
- **Asking switches Termius to that tab, wherever the user currently is.** Dispatching
  `ACTIVATE_TAB` alone only moves the Redux field and leaves the visible route behind,
  so `bridge.js` dispatches `OPEN_TAB` — the local action the tab bar's own click goes
  through — and waits until both `state.terminal.activeTabId` and
  `navigation.localPath` point at the tab before reporting success. A tab in another
  Termius main window, an unknown tab, or a bridge without the method degrades to one
  spoken sentence naming the reason; the question itself still runs, and the reason is
  still reported when the install succeeds. The ordinary task-to-pane allocation
  (`_tmux_focus_follow`) is unchanged, and the question bytes still go to the pane that
  asked.

## 0.5.13 - 2026-12-15

### Fixed
- **The tmux version-gate upgrade note now reaches `run_on_host` and
  `run_script(host=...)` callers.** `_connect_tab(..., tmux=True)` already probed and
  produced the gate note, but both paths dropped the `tmux` part of the result: an old
  or unreadable `tmux -V` stayed invisible until the caller happened to run
  `connect_host`. The note now travels with the tmux info into the per-host result
  block of `run_on_host` (tagged and temporary tabs) and into the `run_script` result.
  A supported version still adds no line at all. The verdict is recorded per tab in
  `LOCK_DIR/<tab>.tmuxgate` (separate from `.tmux`, which only exists after a real
  attach), so the same tab is told the same old/unknown verdict once; a different tab
  is announced on its own first run. The record is removed with the tab, alongside the
  other per-tab state files.

## 0.5.12 - 2026-12-15

### Fixed
- **The short form no longer wipes the goal and the subtask list.** `progress` called
  with `title` + `steps` and no `tasks` used to re-render the whole panel: the goal
  line was cleared and the entire subtask list replaced by that single entry, so one
  short-form call destroyed a list that could not be recovered. The panel body is now
  kept byte for byte and the short form becomes its own `正在做: <title>` section,
  placed after the subtask section and before the footer. Repeated short forms replace
  that section rather than stacking, and once every step is done only the section is
  removed -- the goal and the subtask list stay untouched. The automatic refresh path
  carries an unfinished section across a refresh and drops a finished one. With no
  existing panel, or a panel already finished by the previous round (`DASH_END_MARK`),
  the historical single-doing-subtask render is unchanged. Height folding is confined
  to the subtask section, so section steps are never folded away as subtasks.

## 0.5.11 - 2026-12-15

### Added
- **The dashboard subtask list can come from DSH `todo_write`.** When the DeepSeek
  Harness plugin spawns the server it now injects `TERMIUS_TODO_DIR` and writes the
  session's todo table to `dsh-todo-<tag>.json` (atomic temp file + rename) by
  listening to `tools/result`. A `progress` call without `tasks` reads that file
  (6 h TTL, 256 KB / 40 item caps; a corrupt, oversized or invalid file degrades
  silently to "cannot parse", and an expired one is ignored but never deleted), and
  automatic refresh rebuilds the subtask section from it. A manually supplied list
  still wins: the refresh only replaces the footer in that case. The panel labels the
  source `子任务 (DSH todo · N 分钟前)` while a manual list keeps the plain
  `子任务:` header. An explicit `tasks` argument remains highest priority. The
  claude-code plugin sets no such variable and behaves as before.

### Fixed
- **The plugin `apply()` failed on every load.** Cordis `Context` is inject-only, so
  reading `ctx.sessions` threw `cannot get property "sessions" without inject` while
  the listener arguments were being evaluated, and no listener was ever attached. It
  now reads `ctx.get('sessions')` and treats an absent registry as "skip the check"
  instead of refusing to write.
- **The todo file was never written.** `exec.agent.session.cwd` does not exist on a
  real DSH session (it carries `log` / `header` / `derived` event fields), so the tag
  was always empty. The authoritative source is now
  `workingDirectory.get(session)`, falling back to `session.cwd`, and to a silent
  "no tag" only when neither yields a directory.

## 0.5.10 - 2026-12-14

### Added
- **tmux hosting now has a minimum-version gate.** The probe's `tmux -V` output is
  parsed numerically (never as a string), so `1.8` is below `3.0` while `3.0a`,
  `3.1b`, `3.5a` and `next-3.6` classify correctly. tmux below 3.0, an unreadable
  version string, or an existing command with no `tmux -V` output all stay in plain
  mode with no attach; the note distinguishes "not installed", "too old" (with the
  detected version, the `>= 3.0` requirement and the upgrade advice) and "cannot
  identify the tmux version". `install_tmux` still uses the same awslabs script
  (`tmux >= 3.3`), offline packages and consent rule, but now treats a too-old or
  unreadable version as a reason to upgrade instead of reporting "already installed"
  and silently reusing it.
- **Version self-check stamp.** Loading the server writes one line to stderr with the
  kernel version and the absolute path of the `server.py` that was loaded, and
  `list_hosts` / `list_terminal_sessions` start with `[server 0.5.10]`. DSH and Claude
  Code may load different runtime copies on one machine; the banner makes each
  process's file visible. Nothing compares against an expected version.

### Fixed
- **Automatic dashboard refresh no longer wipes the subtask list.** The refresh path
  used to replace the rendered panel from scratch, dropping the task titles, steps and
  status glyphs. It now keeps the existing subtask section byte for byte and replaces
  only the footer (command summary, timestamp), and it never prints the "task list not
  ready" footer over an existing list.

## 0.5.9 - 2026-12-14

### Fixed
- **`-N` shared-tab convergence now actually runs.** The previous gate called
  `_tmux_live` and refused to converge while any pane was `busy`. `tmux list-panes`
  describes the whole shared session, so every tab attached to that session reports
  the identical pane list -- including the caller's own running command -- and the
  gate could not distinguish tabs at all. In practice convergence was skipped on
  every real call. Closing a duplicate only sends `closeTab` (it never runs
  `_tmux_cleanup`), so the session, its windows and every task keep running; the
  session-wide busy test was therefore both unsafe and useless. It is removed. The
  remaining gates are tab/identity-level: only rank >= 2 `tmux <host>-N` tabs are
  eligible, the canonical `tmux <host>` tab is never closed, and a duplicate is left
  alone when another identity holds an active claim on it, when it is dirty/blocked,
  disconnected, a user tab without `.shared`, or a same-named tab of another scope.
  The `.tmux` cache-recovery path from 0.5.8 is unchanged.

## 0.5.8 - 2026-12-14

### Fixed
- **One host keeps one shared tmux tab even when its `.tmux` cache is gone.** The
  `.shared` membership record is the authority; `.tmux` is a rebuildable cache. Joining
  a shared tab used to return "no shared tab" as soon as `_read_tmux_any` was None, so
  `_connect_tab` opened a fresh tab on every call: each one attached to the same `agent`
  session and was named `tmux <host>-2`, `-3`, ... without bound. A shared tab whose
  record still exists is now recovered (`has-session` via the out-of-band channel, then
  state reconstruction or re-attach) and joined instead. Termius reconnects, cleanup and
  the failed-kill path below can all leave this cache missing, so recovery treats it as
  a normal state rather than an unusable tab.
- **A failed `tmux kill-session` no longer deletes `.tmux`.** `_tmux_cleanup` used to
  mark `session_killed=True` and clear the state whenever the control call returned,
  without checking tmux's exit code. A stale session name or an unreachable server made
  the cache disappear while the tab, `.shared` and the tmux session stayed alive; the
  clear now happens only on `rc == 0`.

### Added
- **Existing `-N` shared tabs are tried and then converged.** Before a new tab may be
  opened, every record-backed candidate is tried in suffix order (the base first, then
  `-2`, `-3`, ...), and title-only orphans keep the old "must not outrank the best
  record" rule so a user-renamed tab is not taken. After a successful join onto the
  canonical `tmux <host>` title, redundant scope-matched `-N` tabs are closed by
  disconnecting their Termius view only -- not through `_tmux_cleanup`, so the shared
  session and its task panes keep running. The pass is best effort and leaves alone a
  tab another identity is claiming, a blocked tab, a user tab, a tab of another scope,
  and every tab while a task pane is busy.

## 0.5.7 - 2026-12-13

### Added
- **A dashboard stops itself after an idle period.** The render loop used to run until
  every subtask was `done`, which never happens for the seed panel created when a tab
  enters tmux, so a `sleep` loop kept spinning on every connected host forever. The
  loop now stops when the state file has not been rewritten for
  `TERMIUS_TMUX_DASH_IDLE` seconds (default 30 minutes; `0`/`off`/`disabled` turns the
  self-stop off, and `30m`/`1h` are accepted). A state file that never appears counts as
  idle from the loop's own start, so it cannot spin forever either. The stop sequence is
  the same as the all-done path — set `@agent_dash_paused=1`, print a notice and exit —
  but the notice says how long there was no `progress` update and that the next
  `progress` takes the panel back. A `progress` call rewrites the state file atomically,
  which renews the clock. The idle check adds no per-round fork: a shell counter is
  bumped every poll and `date` runs once per check window (60 s by default).
- **`stop_dashboards(session_tag)` stops every panel of an identity in one call.** It
  finds every tab whose tmux state carries this identity's work window plus plain tabs
  the identity still owns, and stops each dashboard. A running loop gets a `@@STOP@@`
  marker in its state file; the loop prints one final "stopped" panel, sets
  `@agent_dash_paused=1` and exits, handing the pane back to the shell. If the state
  file cannot be written (no out-of-band channel) a targeted `C-c` is used instead. A
  pane whose foreground is a user's program is never interrupted, and a borrowed
  dashboard (degraded control pane) is marked so the restore path does not restart it.
  Each tab gets its own result line (stopped / already stopped / nothing to stop /
  plain mode / tab closed / failure); one failure does not abort the rest. Ordinary
  `progress` calls never stop anything, and the next `progress` resumes a stopped loop.
- **Expired dashboard state files are cleaned when a tab enters tmux.** State files are
  named after the tab id, so every Termius reconnect left another
  `/tmp/termius-mcp-dash-*` file behind. Entering tmux mode now removes files with that
  exact prefix that belong to the current uid and have not been touched for 24 hours.
  Active dashboards rewrite their file on every `progress`, so a live client's file is
  never in the window; unreadable files are skipped silently and a failure is only a
  note on the connect result, never a connect failure. Only the out-of-band channel is
  used, because the screen path types into a pane.

### Changed
- **Dashboard render loop v11.** `TMUX_DASH_VER` is now `"11"`. State files are keyed by
  the owner and the **work window name** instead of the tab id and carry a `-v2-` format
  marker, so a Termius reconnect (which mints a new tab id) continues the same panel
  instead of resetting it; each work window gets its own file. A v10 loop is stale and is
  restarted by the next live snapshot through the existing repair path
  (`_tmux_dash_repairs` → `_tmux_dash_start(restart=True)`).
- **Expired dashboard files are cleaned by format.** Old tab-id-keyed files (no `-v2-`)
  are never read by a v11 loop and are removed after one hour; current files keep the
  24-hour rule. Both still require the current uid and the `termius-mcp-dash-` prefix.

### Fixed
- **A Local Terminal whose shell is itself WSL bash now gets the out-of-band channel.**
  The tmux probe runs *inside* the tab, so it sees Linux and a working tmux and reports
  `wsl: false`; the MCP server is a Windows process whose PATH has no tmux, so
  `_tmux_oob_argv` returned None. Everything that depends on the channel then failed:
  the tab was never renamed to `tmux`, no `.shared` was written, a second identity could
  not find it, and the degraded screen path kept creating `kcctl-*` windows it could not
  confirm. `_tmux_oob_argv` now asks `wsl.exe` whether it has tmux when no native tmux
  is on this machine (one short probe, cached; missing wsl.exe, a failure or a timeout
  is a clean None, never an exception), and `_tmux_enter_mode` records `wsl` on the tab
  so every later path agrees. The dashboard state file for such a tab is
  `/tmp/termius-mcp-dash-*` instead of a Windows `C:\...` path that the WSL loop cannot
  stat.
- **A dashboard now survives a Termius reconnect.** Its state file was named after the
  tab id, so every reconnect (a new id) started an empty panel and orphaned the old file.
  The key is now `owner + work window name`, which the tmux session keeps across
  reconnects; each work window (`<prefix>-<tag>`, `-2`, ...) has its own file, and the
  file name carries a `-v2-` marker so the GC can tell it from the old format.
- **`progress` no longer writes to whichever tab the human last clicked.** It used the
  `active` fallback of `_resolve`. Panel tools now have their own target selection: an
  explicit `session=`, otherwise this identity's single tab, otherwise the only tab with
  a recorded dashboard; anything ambiguous is refused with every candidate listed as
  `name (id prefix)：有/无 dashboard`. A tab the human opened is never a target.
- **`run_on_host` and `run_script` can drive the target host's dashboard.** Both accept
  `goal` / `stage` (as in `progress`) and write them to **each host's own** panel,
  creating one when the tmux tab has none. Without them an existing panel gets a
  redacted, 80-character command summary as its latest action (no dashboard is created).
  Updates only use the out-of-band channel — without it they are skipped with one note,
  never routed through the screen/kcctl path — and a dashboard failure never changes the
  command's output or exit status. `password` / `token` / `secret` / `apikey` / `key=`
  values are masked as `***`.
- **A failed `progress` now says the panel is dead.** The old "面板未更新" line was easy
  to ignore; it now says the dashboard has stopped updating, asks for the line to be
  reported to the user, and names the likely causes (no out-of-band channel, or an
  unwritable state-file directory). It is still a return value, not an exception.
- **`kcctl-*` creation no longer strands unmarked windows.** `_tmux_command_mode` checks
  the client's current screen first: a tmux `:` command prompt left open by an earlier
  command is cancelled with Esc before anything is typed, and if it cannot be cleared the
  call refuses to type at all. If a newly created control window cannot be confirmed,
  `_tmux_create_control` now kills it before raising, so no unclaimed `kcctl-*` window is
  left behind.

## 0.5.6 - 2026-12-13

### Fixed
- **A local PowerShell tab no longer fails to host tmux.** Every command built by
  `_tmux_host_cmd` was inline: the whole script was typed into the tab as one command
  line. On a Windows local tab that line is handed to PowerShell, whose parser cannot
  read the multi-statement POSIX script, so the tab fell back to plain mode with "not at
  a shell prompt" and left a `>>` continuation prompt behind. The PowerShell and cmd
  branches now require a `script_path` and return `wsl.exe -e sh <path>`; called without
  one they raise instead of guessing at an inline form. The posix, posix+WSL and fish
  spellings are unchanged.
- **Long scripts are staged to a file instead of being typed.** `_tmux_plain_run` and
  the install path put a PowerShell/cmd script on disk first (`_tmux_stage_script`,
  UTF-8 bytes written as-is so line endings are not translated, mode 0700) and pass only
  the path on the command line, so a long `tmux set-option` run can no longer be cut off
  by an input line limit or clobbered by the shell's parsing. A local tab stages under
  `XFER_DIR` and addresses it by its `/mnt/...` WSL spelling; an SSH Windows host uploads
  to that host's `%TEMP%` over SFTP. Local and remote copies are removed on success,
  failure and timeout alike, and a staging failure is reported rather than falling back
  to inline. The out-of-band channel is not touched and is still preferred wherever it
  works, so this only affects the paths that had no choice but to type.
- **`open_local_tab` hosts tmux exactly once.** `_tmux_after_connect` was called from
  both `_tab_for_run` and `_open_tagged_local` (the latter inside
  `contextlib.suppress`), so a freshly opened local tab ran the probe twice and any error
  from the second round trip was silently dropped. The duplicate call and its now-unused
  `allow_join` parameter are gone, and the remaining call is no longer suppressed.

## 0.5.5 - 2026-12-13

### Added
- **Subtask list in `progress`.** `progress` now takes `tasks`, one entry per subtask:
  `{title, status: todo|doing|done, summary, steps}`, plus an optional one-line `goal`
  shown above the list. A `done` subtask collapses to its title and one-line `summary`
  and never renders its steps; a `doing` subtask renders its numbered steps, and several
  subtasks may be `doing` at once for parallel work; a `todo` subtask shows only its
  title. Passing `title` + `steps` without `tasks` keeps working unchanged: it is one
  `doing` subtask and the title is not treated as the goal.
- **The panel stops when the job is done.** When every subtask is `done` the rendered
  file ends with `@@END@@`; the loop prints the panel without that line, sets
  `@agent_dash_paused=1`, and exits so the pane returns to a shell prompt and stops
  redrawing. A later `progress` writes the file and starts the loop again with one
  `send-keys`, after clearing a half-typed command line with `C-u` (never `C-c`); a pane
  whose foreground is another program (vim, less, ...) is left alone and the result says
  why. Every repaint clears the scrollback with `\033[3J`, so scrolling up cannot show
  stale frames.
- New tests cover the subtask statuses, the old `title` + `steps` form, the end marker,
  height folding and the paused-loop resume/occupied paths.
- **The dashboard can show a preliminary stage before a task list exists.**
  `progress` accepts `stage` (one line: what is being investigated) and `activity`
  (a short feed of recent actions). With no `tasks` it renders a preliminary panel —
  goal, stage, activity and a "task list not ready" footer, with no `子任务:` section —
  so the pane is useful while the job is still being scoped. A call with a non-empty
  `tasks` replaces that content wholesale; stage/activity are never folded into the
  task panel or left in the recent line, and a preliminary panel never trips the
  all-done stop.
- **The dashboard is created when the tab enters tmux.** An existing work window whose
  only pane is an idle shell gets its dashboard inside the same configure round trip,
  and new sessions/windows already do; the seed now says the session is ready and the
  task list is being prepared instead of showing an empty "waiting" shell. The new
  `TERMIUS_TMUX_EARLY_DASH=off` switch restores the old on-demand creation. A failure
  to create the dashboard never fails the tab/connection: it is reported as a note
  alongside the normal success. `TMUX_DASH_VER` is now 9.

### Changed
- **The dashboard redraws only when its state file changes.** The render loop remembers
  `mtime:inode:size` (GNU `stat -c`, with `stat -f` for BSD/macOS; when neither works it
  falls back to redrawing on every poll) and clears + prints the panel only when that
  value differs. The first iteration always draws. `progress` atomically replaces the
  file, so the inode changes on every update and two updates inside the same second are
  still seen.
- **Sub-second polling.** The loop checks `mtime:inode:size` every `TMUX_DASH_POLL`
  (0.25 s) instead of once a second, so the focus move `progress` performs right after
  writing the file and the repaint of the new content appear to happen together. It
  probes fractional `sleep` once at startup (`sleep 0.01`) and falls back to whole
  seconds when the host's `sleep` rejects it, so the loop never errors or spins.
- **No per-second heartbeat.** The loop no longer prints `刷新: HH:MM:SS`; it prints one
  static `刷新: 内容已更新` line only on an actual repaint. The panel's `更新:` line still
  comes from the state file itself. `TMUX_DASH_VER` is now 8, so the next live snapshot
  restarts loops started by any older version.
- **Focus stays a Python-side decision.** `progress` remains the only place that moves
  the focus (right after writing the file), through the tested
  `_dashboard_focus_blocker`; the loop never runs `select-pane`/`select-window`, so one
  update cannot trigger two focus grabs. The rules are unchanged: every attached client
  must be on an agent-owned pane, none may have typed within the quiet window, and
  copy-mode is never interrupted.
- Because the change-driven loop has no changing heartbeat line, the degraded control
  path's heartbeat probe no longer finds one; borrowing a dashboard therefore declines
  and that path conservatively falls back to its independent control window.

### Fixed
- **Height folding no longer cuts into a running subtask.** Folding an early finished
  subtask deleted lines using an index that drifted once a block had been folded, so a
  later fold could remove part of a `doing` subtask's steps. Finished blocks and their
  tasks are now dropped together, and the `@@END@@` decision is made before folding so
  an all-done panel keeps its marker even when the height folds every finished block.
- **The `paused` pane field was never parsed.** `_tmux_parse_panes` still split pane
  rows with `maxsplit=16` after `TMUX_PANE_FMT` had grown to 18 fields, so
  `@agent_dash_paused` was appended to the `borrowed` value and the `paused` key was
  always empty. `progress` therefore never took its resume-the-render-loop branch. The
  split now uses 17 separators for 18 fields, `borrowed` and `paused` are independent,
  and a new round-trip test derives the field count from `TMUX_PANE_FMT` and checks the
  parser's split limit, so the two cannot drift apart again.
- **A resumed loop now refreshes its pane markers.** `_tmux_dash_resume` restarted the
  render loop but left `@agent_dash_ver`, `@agent_dash_paused` and `@agent_since` at
  their pre-resume values, so a live panel advertised the old version and "paused"
  forever: `_tmux_dash_repairs` would never replace it again, and every later `progress`
  re-entered the resume branch and reported "no restart needed". The marker writes are
  now chained with `&&` after the `Enter` that starts the loop (a failed send leaves the
  old values in place) and only touch those three options; the state-file path and the
  task/owner markers are still left alone. The loop version was bumped to 8 so panes
  carrying the lying markers are rebuilt by the next live snapshot.
- **A stale `paused=1` marker can no longer hide a live loop.** `@agent_dash_paused` is
  written by the loop itself, so a loop from an older version (or a resume that did not
  backfill the marker) can carry a stale "1" while still running. `_tmux_dash_repairs`
  treated that marker as proof the pane had been handed back and never replaced the old
  loop, and `_tmux_dash_resume` returned "no restart needed". The pane's foreground
  command is now the fact: a new pure `_tmux_dash_handed_back` predicate only believes
  the marker when the foreground is a shell. A stale loop whose foreground is one of
  the loop commands is restarted with `restart=True`, and `_tmux_dash_resume` returns
  `TMUX_DASH_RESTART_NEEDED` for that state so `progress` hands it to the live repair
  path instead of typing a second loop. User programs (vim, less, ...) and copy-mode
  still block all typing. `TMUX_DASH_VER` is now 8.

## 0.5.3 - 2026-12-13

### Added
- **Dashboard pane in every work window.** The first pane of `<prefix>-<session_tag>` is
  now kept as a dashboard: it is marked `@agent_state=dashboard` (plus the usual
  `@agent_owner`, `@agent_dash`) and runs a one-second `clear + cat` loop that renders a
  per-tab/per-identity state file. The task pool always skips it, so one work window now
  holds a dashboard plus at most three task panes; the fourth concurrent task opens the
  next work window exactly as before. The dashboard is created when a work window is
  first built, rebuilt by the next live snapshot if a human kills it, and recognised
  again after a Termius reconnect (a new tab id changes the state-file name, so the loop
  is restarted against the new file).
- **`progress(title, steps, note, session, session_tag, focus=true)`.** Agents (DSH and
  Claude Code) use it to keep the dashboard current: a one-line task title, a list of
  `{text, status: done|doing|todo, note}` steps, and one optional recent note such as
  `699 passed / 7 failed`. The server renders the panel (step number + ✅/▶/⬜ + note +
  recent info + update time), wraps it to the dashboard pane's width using East-Asian
  display widths rather than `len()`, and writes the state file atomically. A progress
  update never types into a pane, so running tasks are not disturbed.
- **Focus policy for the dashboard.** After an update the server may move the client's
  focus to the dashboard only while every attached tmux client is on a pane that carries
  `@agent_owner` (a pane without it belongs to the user) and none of them has had keyboard
  input in the last ~3 seconds, read from tmux's own `client_activity`. Otherwise the file
  is refreshed and the focus is left alone; the tool result says which condition blocked
  it. Copy-mode is refused too. All clients attached to the shared session are checked
  because `select-pane` moves the session's active pane for all of them.
- New tests cover dashboard exclusion from allocation, the 3-task-slot limit, Chinese
  display-width alignment and narrow-pane wrapping, both focus no-switch conditions, and
  a real-tmux kill-and-rebuild cycle.

### Changed
- **The dashboard doubles as the degraded control pane.** When the out-of-band channel is
  unavailable, orchestration first borrows this identity's primary dashboard pane as the
  screen-path control pane instead of creating a `kcctl-*` window. The render loop is
  stopped only after two different heartbeat timestamps prove it is alive; a dashboard
  with no heartbeat, a user program in the foreground, or copy-mode is left untouched and
  the independent control window remains the fallback. On out-of-band recovery the
  borrowed pane is restored to `@agent_state=dashboard` and the loop is restarted with
  its state file intact — it is never killed. `progress` keeps updating that file while
  the pane is lent out, so the latest panel appears as soon as it is restored.
  `tmux_status` reports `control-mode=borrowed-dashboard|independent-window|none`.
- **Render-loop heartbeat.** The dashboard loop now prints `刷新: HH:MM:SS` once a second
  (`@agent_dash_ver=2`). Old loops are restarted on the next live snapshots that same
  version check, which is also what makes the borrow liveness check possible.
- `tmux_status` labels a dashboard pane and the tool descriptions now say "1 dashboard +
  3 task panes" instead of "4 task panes". `tmux_reclaim` never counts or kills a
  dashboard.

### Fixed
- **Step indentation in the rendered panel.** `_wrap_display` drops whitespace at the
  start of a line, but the step prefix and the `↳` note continuation both built their
  indent into the string being wrapped. A step without a note therefore had its number
  flush to column 1 while steps with a note stayed aligned; once the list reached ten
  steps the right-aligned index padding disappeared the same way, and a wrapped `↳` line
  lost its indent entirely. The indent (including the index padding) is now applied after
  wrapping and never handed to `_wrap_display`.

## 0.5.2 - 2026-12-13

### Added
- **Shared tmux tab.** A tab that attaches to tmux is renamed to `tmux` on this machine and
  to `tmux <address>` on a remote host, and its membership is recorded, so *any* client
  identity can reuse it: a different `session_tag`, a different client prefix (`dsh-` vs
  `cc-`) or another MCP process joins that tab instead of opening one of its own. One host
  therefore stays one tab across clients, which is what makes a DSH session and a Claude
  Code session work on the same screen. `open_local_tab`, `connect_host`, `run_on_host` and
  the direct-execution tools (`run_command` / `run_bash` / `run_script` / `put_file`) all
  take part through one resolver: an own idle tab is still preferred, then a shared tab is
  joined, and only then is a new tab opened. Joining types nothing and reads no screen — the
  session-level fields come from the state file and the joiner's own
  `<prefix>-<session_tag>` work window is created by its first command through the existing
  pane pool. `new_tab=true` never joins; the tab it opens becomes shared in turn (`tmux-2`,
  `tmux-3`, ...).
- **Atomic join at attach time.** The tab is renamed to its shared title only after tmux has
  attached, and the session list is re-read immediately before that rename: if another
  identity opened the shared tab in the meantime, this one closes the tab it just created and
  joins that one instead. The race window shrinks from the whole probe-and-attach sequence
  (seconds) to a sessions read plus one rename (tens of milliseconds), which is what keeps
  two clients starting at once on the same tab instead of leaving one of them a duplicate.
- **Orphan recovery after a Termius reconnect.** A reconnect gives a tab a new id and drops
  its per-tab files while the tmux session lives on. A tab titled `tmux` / `tmux <host>`
  with no record is re-adopted, but only once an out-of-band `tmux has-session -t agent`
  succeeds; a status bar means join as-is, a clean prompt means the tab was detached and is
  re-attached before joining. A tab a human merely renamed to `tmux` is still refused when
  no such session exists.
- `list_terminal_sessions` marks a shared tab with `[shared <title> members=N]`.

### Changed
- **Per-identity tmux state.** The single `<tab_id>.tmux` file now carries the session-level
  fields plus a `work` section per client identity, so two clients sharing one tab no longer
  overwrite each other's work-window, control-pane and temporary-path records. The previous
  flat layout is still read and is migrated into a section on the next write.
- **Shared tabs are protected.** `close_tab` refuses while another identity is still a
  member (and drops `.shared` once the last one leaves), automatic convergence never closes
  one, the pager-escape path marks it blocked instead of closing it, and any member may take
  over another identity's claim — last writer holds the tab. A shared tab also refuses the
  degraded screen channel outright: with the out-of-band channel down it fails loudly and
  points at `new_tab=true`, because typing into a screen other identities share cannot be
  made safe by taking turns.
- **Delegating to Claude Code.** `POLICY.md` and the `termius-remote-ops` skill now spell out
  three things: pass `allowedTools` (`mcp__plugin_termius-mcp_termius__open_local_tab` /
  `connect_host` / `run_on_host` plus the exec and `close_extra_tabs` tools), tell it in the
  task text to run every command through Termius with its own `session_tag`, and open the
  task with an environment hint naming the tab already in use — `tmux` locally,
  `tmux <address>` remotely — or stating that a host has no tmux, so it neither opens a
  second tab nor installs tmux.

### Fixed
- **`run_script` failed on every tagged tab in tmux mode.** `_tmux_run_script` called
  `_tmux_exec` without its `tag`, so the exec read the state file for this process's
  temporary section instead of the caller's, found nothing, and reported `tab 不在 tmux
  模式` — the script was never run. The tag is now forwarded, and a regression test pins
  it.
- **A shared tab could never be closed again.** `members` records who *may* reuse a tab,
  and an identity is only ever added, so using it as the close gate made the tab
  permanently unclosable once any second client had joined — one leftover member per
  delegated task. `close_tab` now gates on the live claim instead (which expires by pid and
  idle timeout, and is what actually means "someone is typing right now"), and drops this
  identity's membership after a successful close.
- **Direct-execution tools opened a second tab.** With no idle tab of their own they called
  `openLocalTab` straight away, so a fresh Claude Code session ran next to the shared `tmux`
  tab in a second tab of its own. They now go through the resolver above, and a joined tab
  keeps this identity's claim only for the duration of the call.
- `_target` (the common entry for `put_file`, `get_file` and `run_script`) releases the
  claim it created only when it really opened a tab, so joining a shared tab no longer
  looks like an opened tab in its cleanup path.

## 0.5.1 - 2026-12-13

### Changed
- **tmux focus follows any agent pane.** Before every dispatched command the client probes
  the session's active pane and moves the focus to the pane the command runs in whenever that
  pane belongs to *any* agent client — it carries both `@agent_state` and a non-empty
  `@agent_owner` — instead of only to the client that is acting, and no longer only when a
  pane is created: a reused idle pane is followed too. A human sitting on `dsh-<tag>` while
  Claude Code works in `cc-<tag>` now sees that output. A pane the human opened carries
  neither marker and is still never stolen, and a pane in copy-mode keeps the focus so a
  scrollback read is not yanked away.
- **Dispatching Claude Code through Termius.** `POLICY.md` and the `termius-remote-ops`
  skill now spell out that delegating work to Claude Code means passing `allowedTools`
  (`mcp__plugin_termius-mcp_termius__open_local_tab` / `connect_host` / `run_on_host` plus
  the exec and `close_extra_tabs` tools) and telling it in the task text to run every
  command through Termius with its own `session_tag`, so its output lands in a `cc-<tag>`
  window of the shared tab instead of an invisible built-in `Bash`.

## 0.5.0 - 2026-12-13

### Added
- **tmux hosting.** After a tab's shell is up, `connect_host`, `open_local_tab` and
  `run_on_host` probe tmux (inside WSL on Windows, never native). When present, the tab is
  attached to one shared session per host, always named `agent`; every client and every
  `session_tag` uses it, so one host stays one tab. Work windows are named
  `<client-prefix>-<session_tag>` (`dsh-tmux-mcp`, `cc-mti-platform`, ...; `-2`/`-3` for
  more, `<prefix>-tmp-<token>` for a temporary tab with no tag). A work window left at a
  legacy name (such as `work`) is renamed in place to this format when the tab
  reconfigures or the next live pane snapshot is taken; other clients' windows and the
  user's windows are never renamed.
  Window- and pane-level
  `@agent_owner` keeps one client's windows and panes isolated inside the shared session:
  one client never reuses, rewrites or reclaims another's. Commands from `run_command` /
  `run_bash` / `run_script` / `run_on_host` run in the panes of those work windows: reuse
  an idle one first, then split right, split the right pane downwards, split the left pane
  downwards (four task panes per window), and open a new work window for a fifth
  concurrent task.
  A **control pane** — the pane the client types into on the degraded (screen) path — is
  created **only when it is actually needed**, in a window of its own
  (`kcctl-<8hex>`, marked `@agent_window=control`), so a host whose out-of-band channel
  works never shows one at all. Creating it types nothing into any pane (the tab's shell is
  held by `tmux attach`, so the creation goes through tmux's own command mode) and if the
  new pane's id cannot be read back from the status bar the call fails instead of typing
  blind. The work panes are ordinary panes carrying no control marker, and a pane left over
  from the old design that still carries one is migrated back to `idle` the next time it is
  seen (a pane the user opened, which has no marker, is never touched). The first time an
  older session is seen, work windows are adopted by their `<prefix>-<tag>` name and panes
  carrying an agent state are stamped with the owner; windows and panes that cannot be
  attributed this way are left alone. Once the
  out-of-band channel is back and has stayed up for `TERMIUS_TMUX_CONTROL_GRACE` (default
  60 s, and the count restarts on every degradation), the control window is torn down
  again: `kill-window` when it holds nothing else, `kill-pane` plus
  `set-option -u @agent_window`/`@agent_owner` when a human has split something into it — their panes are
  never killed, and a control pane busy in the foreground only defers the attempt by one
  grace period. The check and the teardown run in one tmux invocation, so nothing can be
  typed in between. Enabling tmux hosting also sets `mouse on` for that session (not
  globally). Before every keystroke
  the client is switched back to the control window with the prefix read from tmux itself,
  the active pane is confirmed from the status-bar marker (`>>KCP:#{pane_id}<<`, with
  `status-interval 1`) and the visible cursor row as fallback, and a write command
  additionally proves that the control pane's own rectangle did not change — if any check
  fails the call returns an error and types nothing. Everything read back is cropped to
  that rectangle row by row and column by column (`raw_lines` from the bridge keeps
  physical rows, because soft-wrapped logical lines cannot be indexed by `pane_top`), so
  output from the panes above, below and beside it can never be mistaken for the control
  pane's own. Completion is the exit-code marker, never a prompt (pane borders and the
  status bar make prompt matching unreliable). A task still running at `timeout` returns the
  output so far as `status=running` and keeps its pane. Idle panes are reused and reclaimed
  after `TERMIUS_TMUX_IDLE_TTL` (default 600 s). No tmux means the tab stays in plain mode,
  unchanged; `TERMIUS_TMUX=off` disables automatic hosting.
- **Out-of-band tmux orchestration.** Once a tab is hosted in tmux, the pane pool is
  driven without reading the terminal screen. A **local** tab runs the tmux primitives
  through a subprocess on this machine (`wsl.exe` inside WSL on Windows); an **SSH** tab
  runs them over Termius' own SSH connection through an exec channel injected from
  `server.py` (the packaged bridge is untouched). Completion and output are the
  command's exit status and text, not prompt matching or a stable screen, so a flooded
  control pane or a noisy neighbour pane cannot make a command fail. A caller's command
  still goes into its tmux pane through `send-keys` and stays visible; only the
  orchestration primitives leave the terminal. `send_text`, `send_key` and
  `read_terminal` use the same channel in tmux mode. If it cannot be established
  (unsupported protocol, a Termius build without exec, tmux unreachable), the old
  screen-confirmed path is used and the result says `已降级` with the reason; a write
  whose channel breaks after sending is never replayed through the screen (it might run
  twice). `history-limit` is raised to 50000 when it is smaller, both the global default
  and this session's value, so a 2000-line output keeps its first line — ours and the
  sessions the user opens later alike, while a value the user already set higher is left
  alone. It is a ceiling that grows on demand, so raising it reserves no memory. A pane
  settles `history-limit` when it is *born*, so the raise happens before any window or
  pane of ours is created, and an already-existing pane keeps its old value. Long output
  is read back by widening the capture range up to that limit when the start marker is not
  in the 400-line window — on the out-of-band channel only, since a wide capture on the
  screen path would flood the control pane. `_tmux_sudo` remains the one path that must
  switch the client to the target pane, because Termius' renderer types the saved
  password.
- `tmux_status` (session, live geometry), `tmux_reclaim` (kill
  idle task panes now; busy, copy-mode and human-split panes are never touched), and
  `install_tmux` (the non-interactive awslabs script, an offline `.deb`/`.rpm`/`.tar.gz`
  package, or a package URL; WSL on Windows; only installed when the human agrees). After
  a successful install tmux is re-probed and the tab continues in tmux mode without a
  reconnect.
- `send_key(..., pane='%N')`: in tmux mode, ctrl-c / q / esc go to the running task pane
  (or the named pane) instead of whichever window is on screen.
- Real-tmux integration harness (`tests/tmux_live.py`): an outer tmux pane stands in for a
  Termius tab, and `tests/test_tmux.py` covers probes (present/absent/WSL), unconfirmed
  control-switch refusal, pane allocation order and the 4-pane limit, reclaim triggers, and
  marker-only completion.
- `plugins/claude-code/`: a Claude Code plugin that installs the whole integration in one
  step — `.mcp.json` registers the `termius` stdio server (still exposed as `mcp__termius__*`)
  and `skills/termius-remote-ops/SKILL.md` ships the skill, both picked up by the plugin
  loader. No hand-written `mcpServers` entry, no `SKILL.md` to copy, no venv to build:
  `scripts/launch.mjs` provisions the Python runtime (venv plus the `mcp` / `websockets` pins
  parsed from the server's own PEP 723 header) on first start, and a `SessionStart` hook
  pre-warms it before the MCP handshake. A cross-process `mkdir` lock with owner-pid liveness
  checks keeps the hook and the launcher from installing into one venv at the same time, and
  takes over immediately when the launcher is killed by the MCP startup timeout. The bundle
  carries its own copies of `server.py` / `bridge.js` / `SKILL.md`, kept byte-identical to the
  repository sources by `scripts/sync-runtime.mjs`.
- `.claude-plugin/marketplace.json` at the repository root: install with
  `/plugin marketplace add wuzhengmao/termius-mcp` followed by
  `/plugin install termius-mcp@termius-mcp`. The marketplace entry points at the npm
  package `cc-termius-mcp@<version>`; the plugin's `runtime/` copies and generated
  `SKILL.md` are no longer committed, because `prepack` / `prepublishOnly` regenerate them
  from the repository sources before packing. `.github/workflows/publish.yml` gained a
  manual `package` input (`claude-code` / `deepseek-harness` / `both`) so either package
  can be published on its own; a unit test keeps `package.json` and the marketplace
  entry's package name and version in sync.
- `run_bash(command, session?, timeout=30, sudo=false, session_tag?)`: one command line
  that always means what it means in bash. A POSIX tab runs it exactly like `run_command`;
  a local PowerShell, cmd or fish tab hands it to Git Bash through a private file, so
  `&&`, `||`, pipes, `$(...)`, redirections and bash quoting work on Windows too, and the
  tab's own shell never parses the caller's text (quotes, `$VAR`, backslashes, `!` and
  Chinese arrive unchanged). After a Git Bash run the tab is moved to the directory bash
  ended in, so the next `run_bash` / `run_command` starts there. `exit N` and bash's 127
  are returned as the call's `exit=N`; `sudo=true` stays POSIX-only, and a non-POSIX
  **remote** tab is refused rather than run on the wrong machine. Without a tag it uses
  the same temporary, self-closing Local Terminal as `run_command`.
- `.github/workflows/publish.yml`: publishes `dsh-termius-mcp` and `cc-termius-mcp` from a
  `v<MCP-version>` tag, where the version is `server.py`'s `__version__` (also the top
  `CHANGELOG.md` heading). One tag publishes both packages, each at its own
  `package.json` version; the plugin versions are independent of the tag and of each
  other. `workflow_dispatch` is kept as a manual fallback for a single package
  (`claude-code` / `deepseek-harness` / `both`) with a `latest` / `next` dist-tag; it
  checks `server.py` against `CHANGELOG.md` but has no git tag to validate. Every publish
  job runs `npm run verify` before `npm publish`, so a failing test or a stale runtime copy
  cannot be published. It uses npm provenance and refuses to publish a version that
  already exists. `NPM_TOKEN` must be an npm Automation token or a Granular token with
  bypass-2FA enabled; a regular token gets a 403 when the account has 2FA.
- `skills/termius-remote-ops/POLICY.md`: a short shared policy for the Termius-first
  convention, now shipped by the plugin instead of relying on a per-machine `AGENTS.md`.
  `plugins/deepseek-harness/` registers it as an always-on system prompt section
  (`ctx.systemPrompt.section`, name `termius-mcp:policy`, optional service — a missing
  `systemPrompt` only logs a warning), and the source `SKILL.md` description now routes
  local build/test/git commands to Termius too.
- `plugins/claude-code/`: the same `POLICY.md` is injected at `SessionStart` via
  `hookSpecificOutput.additionalContext`; only the `--check` hook branch writes that JSON
  to stdout, while the normal MCP launch branch keeps stdout protocol-only. Both plugins
  sync their copies from the shared source with `sync` / `sync:check` / `prepack` /
  `pretest`, so the policy cannot drift.
- `close_extra_tabs(session_tag)`: closes this identity's non-primary tabs at the end of a
  task and keeps the primary one. Only a tab that is connected, at a shell prompt, not
  blocked and not claimed by another live tag is closed; every tab left open is reported
  with its reason. `close_tab` closes one tab, `close_all` closes everything including the
  primary, and `close_extra_tabs` sits between them.

### Changed
- Version bumps for this release: `dsh-termius-mcp` 0.2.4 → 0.3.0 and `cc-termius-mcp`
  0.1.2 → 0.2.0. The Claude Code plugin manifest (`plugins/claude-code/.claude-plugin/
  plugin.json`) and the marketplace entry (`.claude-plugin/marketplace.json`, both the
  `source.version` the installer pins and the plugin `version`) are bumped with it, so a
  `marketplace add` resolves the same tarball the publish workflow produces.
- In tmux mode a tab is attached by design, so it looks busy and its screen has pane
  borders/status bar. Tab convergence no longer uses `_at_prompt` for such tabs; it checks
  the pane pool, and never closes a tab because a prompt could not be matched. Closing a
  tab reclaims its idle panes and kills the session only when nothing is running.
- `reset_shell(detect=true)` is refused in tmux mode (the probe could land in a task pane
  the human is looking at); the cached pre-attach answer stays valid.
- The DeepSeek Harness bundle is published to the public npm registry as `dsh-termius-mcp`
  (0.2.0) and installed with `dsh plugin add dsh-termius-mcp@<version>`. Install docs note that
  a domestic mirror (Tencent) may lag and that `--registry=https://registry.npmjs.org` selects
  the official registry for one command.
- `plugins/deepseek-harness/runtime/` is now a build artifact: the two generated copies of
  `server.py` and `bridge.js` are no longer tracked by git. `pretest` and `prepack` regenerate
  them from the repository root, so a fresh checkout keeps one copy in git and the npm tarball
  still ships both files; `bundle.test.mjs` syncs a missing runtime before asserting that the
  copies are byte-identical (drift still fails).
- `plugins/deepseek-harness/package.json`: version 0.2.0, `prepublishOnly` runs `npm run verify`,
  `publishConfig` pins `https://registry.npmjs.org/` so the machine's Nexus default is not used,
  and `private` is removed so npm accepts the publish.
- `plugins/deepseek-harness/SKILL.md` is no longer maintained by hand: it is generated from
  `skills/termius-remote-ops/SKILL.md` by `sync-runtime.mjs`, and `sync` / `sync:check` /
  `prepack` / `pretest` all cover it, so the two skill texts cannot drift.
- `POLICY.md` / `SKILL.md` now forbid the host `bash` / `pwsh` tool for local commands by
  naming the forbidden shell commands (`cat`, `sed`, `head`, `tail`, `awk`, `grep`, `rg`,
  `find`, `ls`) and the tools that replace them (`ops_inspect_local_file` / `Read`,
  `ops_grep` / `Grep`, `ops_glob` / `Glob`, `write` / `edit`), instead of the previous
  wording that named the *action* ("grep file contents with the host's file tools") and so
  read as permission to run `grep` itself. It states explicitly that `ops_grep` / `ops_glob`
  are host retrieval tools whose `scanComplete` / `matchedTotal` / `skipReasons` /
  `definitions` output shell `grep` cannot produce. Motivated by a real session in which the
  host `bash` tool absorbed 642 of 996 tool calls (332 of them `sed -n` source reads)
  because the shell tool's own description outranks a system-prompt policy.
- Tab lifecycle management. Each `(client prefix, session_tag)` now keeps a persisted
  PRIMARY tab (the first tab it created); `open_local_tab` prefers it absolutely and falls
  back to another own tab only when the primary is busy, blocked or held by another live
  tag. After every successful open (reuse or new) it closes the identity's other
  non-primary tabs that are connected, idle at a prompt, not blocked and unclaimed;
  `new_tab=true` still opens a clean or parallel tab but is converged the same way, so the
  count no longer grows without bound. A tab whose id changed on a Termius reconnect (its
  `.opened` record is gone) is adopted back when its visible title is exactly
  `<prefix>-<session_tag>` or `<prefix>-<session_tag>-N` (N >= 2), inheriting the orphan
  record's creation order and primary flag; user tabs, other identities' tabs and tabs
  claimed by another live tag are never adopted. Old `.opened` records without a `primary`
  field keep working: the earliest live tab is treated as primary. `POLICY.md` /
  `SKILL.md` gained the matching tab discipline (use the primary tab, when `new_tab=true`
  is justified, and `close_extra_tabs` at the end of a task).
- Version bumps for this release: `dsh-termius-mcp` 0.3.1 → 0.3.3 and `cc-termius-mcp`
  0.2.1 → 0.2.3. `plugins/claude-code/.claude-plugin/plugin.json` and the marketplace entry
  (`.claude-plugin/marketplace.json`) are bumped with them.
- 控制 pane 不再常驻。它原本是每个工作窗口的 pane 0，`tmux attach` 一进来就占掉一格，而带外
  通道正常时根本用不到它。现在工作窗的四格全是任务 pane（pane 0 也参与分配），控制窗只在降级
  路径真的要键入命令时才建立，带外恢复并稳定一段宽限期后自动销毁——这正是用户提的「用不到的
  时侯就不要显示」。顺带修掉两个旧缺陷：`_tmux_apply_control` 原先只在 `kind=work` 窗口里找
  控制 pane，找不到就直接返回而不更新记录，导致 `tmux_status` 一直报一个早已被 kill 掉的
  pane；早期架构留下的 `kind=control` / `kind=task` 旧窗口既不被认领也不被清理。
- 焦点跟随，但绝不抢人的焦点（server.py:6853 `_tmux_focus_probe`、6865
  `_tmux_focus_follow`）。新建窗口、切分 pane、批量分配任务之前先探测当前活动 pane 是不是
  agent 自己打开的（判据：有 `@agent_state` 用户选项才算，没有标记的是用户自己开的）。是，
  才 `select-window` + `select-pane` 跟过去；不是，创建照做但不移焦点。探测、创建、条件切焦
  合在同一条 tmux 命令里，省掉一次往返、也不留竞态窗口。
- tmux 会话上打开鼠标模式（`set-option mouse on`，server.py:6036）。只作用于本会话，不改
  用全局配置。
- **tmux session naming.** The tmux session is always `agent`; the `agent-<tag>` /
  `agent-tmp-<token>` variants are gone. Every client and every `session_tag` shares the
  one session, while a host still maps to exactly one tab.
- Work windows are named `<client-prefix>-<session_tag>` (`dsh-tmux-mcp`,
  `cc-mti-platform`, ...), with `-2` / `-3` for the second and later windows instead of
  the old hard-coded `work` name.
- Window- and pane-level `@agent_owner`: inside the shared session one client never
  reuses, rewrites or reclaims another client's windows or panes. This is required for
  session sharing; without it, one client's idle reclaim could kill another client's
  busy pane.
- A work window left at the old `work` name is renamed in place to the new format on the
  next reconfiguration or live pane snapshot. The migration is idempotent: names already
  in the new format are left alone.
- Fixed `new-window` failing with `index N in use` under `base-index 1` +
  `renumber-windows off` (oh-my-tmux-style configs), which could stop a second client or
  a fifth concurrent task from opening a window.
- Release versions: `dsh-termius-mcp` 0.4.0 and `cc-termius-mcp` 0.3.0. The Claude Code
  plugin manifest (`plugins/claude-code/.claude-plugin/plugin.json`) and the marketplace
  entry (`.claude-plugin/marketplace.json`, both `source.version` and the plugin
  `version`) are bumped to 0.3.0.

### Fixed
- 连接应答不再报一个已经不存在的控制 pane。`_tmux_after_connect` 复用已在 tmux 里的 tab
  时只读状态文件、不做 live 校准，而 `control_pane` 记录要到下一次 live 查询才由
  `_tmux_apply_control` 清掉；中间这段时间里降级过一次、控制窗又被回收的会话，`connect_host`
  / `open_local_tab` 会说「控制 pane %3（窗口 work）」，`%3` 其实早被 kill。现在复用路径在
  带外通道可用时顺手做一次 live 校准（`_tmux_live`，失败也不影响连接结果），并且
  `_tmux_note` 在带外正常时干脆不报控制 pane——那时它本来就不参与编排，报它只会误导。
  降级路径上正相反，控制 pane 就是编排通道，仍如实报出。实测部署后第一次 `open_local_tab`
  就是这么被误导的，才回头补的这一条。
- `plugins/deepseek-harness/` 注册 skill 时补上 `source: "bundled"`。DSH 的
  `skills.register()` 只给 `invocation` / `provider` 补默认值，`source` 没有默认：
  缺了它注册能通过、skill catalog 也照常列出来，但真正 `<skill>` 加载时抛
  `loaded skill "termius-remote-ops" source must be a string`，技能等于装了用不了。
  这是按 `@deepseek-ai/dsh-skill` 的 `validateDefinition()` 要求补的，官方内置技能
  （如 `dsh-skill-office`）用的也是 `"bundled"`。
- `plugins/deepseek-harness/` 现在轮询等待宿主的 `mcpManager`，不再取一次就放弃。
  `mcpManager` 由别的插件（`@deepseek-ai/dsh-mcp-manager`）提供，而 DSH 不保证本包
  `apply` 晚于它就绪：此前 `bootstrapMcpServer` 里一次性 `ctx.get('mcpManager')` 取不到
  就静默 `return`，Python 运行时、skill 与系统提示段都注册成功了，唯独 MCP 服务器没注册，
  工具因此完全不可见——日志里只留一行 `ctx.get('mcpManager') → undefined` 加
  `缺少 mcpManager，未注册`，且同一时刻隔壁的 tmux 插件已经打出「等待 3 次后出现」。
  新增 `waitForMcpManager()`：间隔 100 ms 轮询、上限 30 s，`signal.aborted` /
  `isDisposed()` 时立刻返回，等到时 trace 出等待次数；轮询定时器 `unref()`，不拖住进程
  退出。超时后仍是 warn + 返回，不抛错，插件其余部分不受影响。测试新增「服务晚于
  `apply` 就绪时仍然注册」，原先「没有 `mcpManager` 时安静跳过」改用 20 ms 注入值，
  不再白等 30 秒。
- tab 卡进分页器（`git log` / `git diff` 底部的 `:`）不再死锁：POSIX shell 上执行的
  `run_command` / `run_script` 会给命令加 `PAGER=cat GIT_PAGER=cat LESS=FRX` 前缀
  （只对本条命令生效；sudo 与 cmd/PowerShell 路径不加）。命令
  没有回到提示符时，`_exec` 先识别分页器并自动按 `q`（无效再试 `ctrl-c`），恢复后清除
  dirty；两者都无效时，本 `(client, session_tag)` 打开的 tab 会被关闭，返回里附上关闭前
  最后约 20 行屏幕内容，用户手开的 tab 绝不关闭。`send_key` 在 dirty 状态下现在放行
  `q` / `esc`，发键后仍未恢复也会自动走同一套脱困流程；`_dirty_message` 按卡住的状态
  提示正确的退出键。超时（`timeout`）命令只做最保守尝试：弱特征（连续 `~`）不触发任何
  按键，强特征也只按一次 `q`，绝不发 `ctrl-c`、绝不关闭 tab，避免打断仍在运行的长命令。
  Windows 的 PowerShell / cmd tab 会在本 `(client, session_tag)` 打开的 tab 上一次性设置
  同样的环境变量（不挂在每条命令前面），Git Bash 脚本也会在开头 `export`；这两条通道
  同样不再进分页器。
- Windows 主机上 tmux 探测彻底失效：SSH 连 Windows 时 Termius 给的默认 shell 往往是
  Git Bash，它是 POSIX、能跑 `sh -c`，但 `tmux` 并不在里面。旧判据只看 shell 种类，于是
  直接在 Git Bash 上判「该主机没有 tmux」，而 WSL 里其实装着一个，tmux 承载整个没生效。
  现在探测分两步：先问本机（`tmux -V`），再问 `wsl.exe -e sh -c 'tmux -V'`；**只有
  `uname -s` 报 MINGW/MSYS/CYGWIN 才去问 WSL**，Linux 主机上绝不碰 WSL。探测结果带上
  `tmux_wsl`，之后 attach、configure、pick/kill session 与带外通道都自动经 `wsl.exe`。
  `install_tmux` 用同一判据（`_tmux_needs_wsl`）决定是否装进 WSL。
- `run_script` 在 WSL tmux 里跨文件系统边界失效：脚本上传到 `/tmp` 再原样执行，可 SFTP
  是 Windows 侧在写盘、执行却发生在 WSL 的 pane 里——两边 `/tmp` 不是同一个目录，上传
  成功也找不到文件，实测报 `SFTP upload failed`。现在按盘符路径求出两套坐标：脚本写成
  `C:/Users/.../Temp/x.sh`，执行用 `/mnt/c/Users/.../Temp/x.sh`；Windows 临时目录问不到时
  明确报错而不是瞎猜一个 `/tmp`。坐标算一次就写回状态文件，省掉后续重复探测。
- pane 在进程重启后永久卡在 busy：状态记在 tmux 的 pane 选项里，跑任务置
  `@agent_state busy`，收尾置 `idle` + `@agent_done 1`，而收尾那一步和命令本体是两条独立
  的 `set-option`。进程在两者之间被重启（改完代码重启 MCP 就会碰上）就留下半截状态：
  `@agent_state` 永远停在 busy，`@agent_done` 却已经是 1。结果是该 pane 被判成一直在跑
  任务，再也不被复用，`tmux_reclaim` 也不收，只能等 idle TTL，用户看到 pane 越堆越多。
  解析 pane 表时把 `@agent_done` 一并取回，done 非空而 state 仍是 busy 就按空闲算；
  真正在跑的 pane，`@agent_done` 是空的，不会被误判。
- 版本号 bump：`dsh-termius-mcp` 0.3.3 → 0.3.4、`cc-termius-mcp` 0.2.3 → 0.2.4
  （Claude Code 的 `plugin.json` 与 marketplace 清单同步）。
- 版本号序列纠正：fork 之后的两天里，MCP 项目版本被逐次按**中版本号**递增，从 fork 时的
  0.4.0 一路涨到 0.14.0，既不规范也从未真正发布过。现在按「默认只升小版本，中版本必须
  经用户明确同意」重排：原 `0.5.0`～`0.14.0` 依次改回 `0.4.1`～`0.4.10`，本次发布使用
  `0.5.0`。插件版本同样按小版本递增（各从 npm 上的 `0.3.3` / `0.2.3` 前进一格），不再
  与其版本线之外的编号挂钩。

## 0.4.10 - 2026-12-07

### Added
- `plugins/deepseek-harness/`: a DeepSeek Harness plugin bundle that installs the whole
  integration in one step — it registers the `termius` MCP server through the host's
  `mcpManager`, registers the `termius-remote-ops` skill, and provisions the Python runtime
  (venv plus the `mcp` / `websockets` pins parsed from the server's own PEP 723 header) on
  first start. No hand-written `mcpServers` entry, no `SKILL.md` to copy, no venv to build.
  The bundle carries its own copy of `server.py`, kept byte-identical to the repository root
  by `scripts/sync-runtime.mjs` (a unit test fails if they drift).
- Bootstrap diagnostics: every step (PEP 723 parse, interpreter chosen, `mcpManager` lookup,
  registration, each failure branch) is appended to `<DSH_HOME>/logs/termius-mcp.log`, because
  a GUI launch has no console and the host logger is invisible to the user.
- 31 offline unit tests for the bundle (`node --test`), covering interpreter probing, venv
  provisioning, skill parsing, the apply/unload contract and the packaged file layout.

### Changed
- Both READMEs now document the bundle as the DeepSeek Harness install path, and say that the
  skill needs no manual copy once the bundle is installed.

## 0.4.9 - 2026-12-06

### Added
- `README.zh-CN.md`: a full Chinese translation of the README, kept section-for-section in the
  same order as the English one (tool table, input safety model, sudo, claims and session tags,
  multiple windows, configuration, tab titles, test suite table, internals). Both READMEs now
  link to each other and to the Chinese install guide in a header line.
- `docs/INSTALL.zh-CN.md`: a complete Chinese installation guide covering one new machine
  end to end — starting Termius with the debug port (including the full-restart trap), venv
  vs uv, the DSH plugin bundle and its three path edits, the Claude Code registration plus
  the `permissions.allow` entry that is required or headless calls are silently denied, a
  seven-step verification checklist, the `(prefix, session_tag)` identity model, house rules
  for which channel runs what, and troubleshooting.
- A `10. 升级` section in `docs/INSTALL.zh-CN.md` (卸载 renumbered to 11): pull, rebuild the venv
  only when the pinned `mcp` / `websockets` versions move, how to make each client pick up the
  new code, when a DSH plugin reinstall is actually needed, the orphan-tab consequence of
  upgrading from 0.11 or earlier, and why moving to another machine is a fresh install.
- The README setup section now links to it.

### Documented
- `open_local_tab` now says in both the feature table and the tool table that opening a tab
  brings the Termius window to the front, which is the point (you should be able to watch the
  agent work) and `close_all` hands the focus back. Previously the docs only promised that a
  busy tab is never interrupted, which left the focus change looking like a surprise.

## 0.4.8 - 2026-12-06

### Fixed
- Tab ownership is now the full identity `(client prefix, session_tag)`, not the tag
  alone. The prefix is the process's existing client prefix (`TERMIUS_CLIENT`, else
  `CLAUDECODE` -> `cc`, `DSH_SESSION_ID` -> `dsh`, else `agent`). A dsh caller and a cc
  caller passing the same tag no longer reuse, see, claim or close each other's tabs.
- `.opened` and `.claim` records now carry a `client` field. Records written by older
  versions have no such field and are deliberately treated as orphans by every prefix:
  invisible, not reusable, not closable and not claimable. This mirrors the earlier rule
  for legacy records without a tag.
- The per-identity lock is keyed by `(client prefix, session_tag)`, so the same tag in two
  clients does not serialise against the other client; file names remain a hash and cannot
  escape the lock directory.

### Unchanged
- The public `session_tag` parameter and all tool signatures are unchanged; callers still
  pass only the tag, and the prefix comes from the process environment.
- Tab titles remain `<client prefix>-<session_tag>` (remote tabs add the host), so the two
  identities naturally get different titles.
- Temporary tabs and user-opened tabs keep their previous one-shot / never-touch rules.

### Tests
- Added `tests/test_client_identity.py` for different prefixes with the same tag:
  invisibility, refused close/claim/read, no reuse, `close_all` scoping, title separation,
  ownerless legacy `.opened`, same-prefix reuse, agent fallback, claim scoping and prefix
  path-safety.

## 0.4.7 - 2026-12-06

### Added
- `session_tag` on every tool. A tag is a caller's persistent identity: its tabs are
  reused and fully isolated, another tag's tabs are hidden/refused, and same-tag calls
  are serialised by a tag lock. The tag is recorded in `.opened`/`.claim`; ownership is
  no longer decided by the MCP process token.
- Untagged callers get a deliberate temporary path: `run_command` / `run_script` (and
  `run_on_host` / `put_file` / `get_file` with a host) open a temporary tab/connection,
  execute, and close it on success, failure or timeout. A close failure is reported as
  `临时 tab <id> 未能关闭，原因 <reason>` and never forced.
- Untagged `open_local_tab`, `claim_terminal`, `release_terminal`, `read_terminal`,
  `send_text`, `send_key`, `shell_info`, `reset_shell`, `rename_tab`, `close_tab` and
  `close_all` are refused with an error naming `session_tag`; untagged
  `list_terminal_sessions` lists only user-opened tabs and says agent tabs cannot be
  identified.
- Tab titles are now `<prefix>-<session_tag>` (host suffix on remote tabs, `-2`/`-3` for
  more); temporary tabs are visibly `*-tmp-<short token>` and never use a tag's namespace.
- Tags are sanitised (`[A-Za-z0-9._-]`, trimmed, 32 chars) before use; an unsafe tag such
  as `../../etc` cannot escape a path, and an empty/Chinese-only tag is treated as absent.

### Changed
- Existing token-based ownership tests were converted to tag ownership: a foreign tab is
  now written with `tag="other"` and is completely hidden from this tag (previously it was
  listed as another session's tab). The old `OWNER` token remains metadata in the state
  files so old records do not crash, but it is never an ownership test.
- `list_terminal_sessions` marks user tabs, hides other tags/temporary tabs, and explains
  why an untagged listing cannot show agent tabs.

### Tests
- Added `tests/test_session_tag.py`: two tags get different tabs, cannot see/close/read/
  claim each other's tabs; `close_all` is scoped; untagged `run_command` leaves the tab
  count unchanged; untagged restricted tools mention `session_tag`; temporary close
  failure is reported; illegal tags are sanitised; same-tag calls serialise; untagged
  `run_on_host` / `put_file` close temporary connections.

## 0.4.6 - 2026-12-06

### Added
- One work tab per session: `open_local_tab()` now **reuses this session's idle Local
  Terminal tab** instead of opening a new one on every call. If that tab is busy, it
  waits a short bounded time and then opens another; it never interrupts the running
  program. `new_tab=true` forces a separate tab. A tab the user opened is never reused.
- New tabs are auto-named by client: `cc-<short>` for Claude Code, `dsh-<short>` for DSH,
  `agent-<short>` when neither is set, with `-2`/`-3` for further tabs. `CLAUDECODE` is
  checked before `DSH_*` because DSH launches Claude Code as a child and both sets are
  present there. Remote tabs include the host: `cc-<short>-192.0.2.10`. Reused tabs are
  never renamed.
- `TERMIUS_CLIENT` names the client explicitly and takes precedence over every automatic
  signal, sanitised to `[A-Za-z0-9._-]`. DSH scrubs *every* `DSH_*` variable from the MCP
  child, so `DSH_SESSION_ID` never reaches the server and tabs were labelled `agent-`
  instead of `dsh-`; setting `TERMIUS_CLIENT: dsh` in the plugin config fixes that without
  the harness having to leak its own variables.
- `rename_tab(session, name)` explicitly renames a tab this session opened; the user's
  tab, another session's tab and an own tab claimed by another live session are refused.
- `close_tab` / `close_all` remain the end-of-work cleanup; they are no longer needed
  between commands.

### Changed
- `open_local_tab()`'s default behaviour changed from "always open a new tab" to "reuse
  this session's idle Local Terminal tab"; the optional `new_tab=true` restores the old
  behaviour. The tests that asserted "two opens get different ids" and "never reuse an
  own tab" were updated for this requirement change.
- `connect_host` / `run_on_host` new remote tabs are auto-named with the client prefix and
  host; `run_on_host` still reuses its idle own tab and a busy remote tab is still refused
  after a bounded wait rather than interrupted.

## 0.4.5 - 2026-12-06

### Added
- `run_script` works on a LOCAL PowerShell tab (a Windows Local Terminal). The script
  and its arguments are written to a private directory under `TERMIUS_FILE_DIR` -- unique
  per call, so two sessions never share a name -- and a small wrapper runs them there.
  The script's text is never typed into the terminal and never passes through
  PowerShell's parser: passed inline, PowerShell re-quotes it and a failing script
  reports exit 0 instead of its own code.
- The interpreter is always named. `interpreter="powershell"`, `"bash"`, `"python3"`,
  ... works, and so does the script's own `#!` line (a POSIX `#!/bin/sh` maps to Git for
  Windows' bash; `#!/usr/bin/env python3` resolves `python3` from PATH). Without one of
  the two the call is refused rather than run under a language nobody asked for.
- `args` reach the script as separate values, split with Windows quoting rules:
  whitespace separates, single or double quotes group, backslashes stay literal (a
  Windows path is not eaten as an escape).
- A `.ps1` is written with a UTF-8 BOM: PowerShell 5.1 reads a BOM-less .ps1 as GBK
  and turns Chinese into mojibake.
- A missing interpreter is an error that names what was looked for, never a silent
  substitute (no Git Bash, no `python3` on PATH, no Microsoft Store alias).

### Unchanged
- The POSIX path is exactly as before: the script is uploaded to the host, run there
  and removed. `sudo=true` still needs a POSIX host.

## 0.4.4 - 2026-12-06

### Added
- `open_local_tab()`: opens a **new** Local Terminal tab in the current Termius window,
  waits for its prompt, claims it, and records it as opened by this session. Every call is
  a new tab; the user's existing Local Terminal is never reused, claimed or touched. The
  returned session id works with `run_command` / `shell_info` / `close_tab` / `close_all`.
- The tab is visible in the user's Termius window, and its shell is identified during the
  open call (so `shell_info` immediately reports `powershell` for the Windows local tab)
  without changing the user's tab.
- The action was captured with path A: hook `store.dispatch`, click the Hosts screen's
  Terminal toolbar button, and record the real action. It is
  `{type:"OPEN_LOCAL_TERMINAL", payload:{windowId}, meta:{windowId, scope:"local"}}`;
  `bridge.js` dispatches exactly that shape and detects the new terminal uuid by diffing
  `state.terminal.all`. The top `+` button in this Termius build opens a `newTab`
  placeholder instead, so it is not used.

### Fixed
- The Setup section only described macOS. It now gives the Windows restart command too, and
  notes that Termius ignores the debug flag on a second launch, so a full restart is required.
- Registering the server assumed `uv`. An alternative that needs no uv is documented: any
  Python >= 3.11 with `mcp==1.27.0` and `websockets==17.2`, pointed at `server.py` directly
  (this is also what a Claude Code project-level `.mcp.json` uses).
- `TERMIUS_LOCK_DIR` / `TERMIUS_FILE_DIR` defaults listed only the POSIX paths; the Windows
  `%LOCALAPPDATA%\termius-mcp\` defaults are now listed alongside them.
- The verified-against line said macOS only. Windows is verified against Termius 10.4.1
  (Electron 43.8.1 / Chrome 150.0.7871.250).
- Documented that several MCP clients may share one Termius: ownership is per process and
  keyed by a uuid minted at startup, so no client can reuse or close another's tabs. The
  trade-off is that tabs accumulate per client.

## 0.4.3 - 2026-12-06

### Added
- `close_tab(session)`: closes one terminal tab, but only a tab this MCP session opened.
  A tab the user opened, a tab another MCP session opened, and an own tab claimed by
  another live session are all refused with an explicit error. The tab's ownership,
  claim, dirty and shell state files are removed, so a later `connect_host` opens a
  fresh tab rather than reusing a dead one.
- `close_all()`: closes every tab this MCP session opened and returns the number closed.
  Non-owned tabs are never touched.
- `run_on_host(..., close_after=false)`: when true, closes the tab(s) that this call newly
  opened after all rounds. A reused tab is left open, and a tab that never connected is
  left open for diagnosis.
- `session` arguments now also accept `#<local_id>` (the saved host id from `list_hosts`),
  matching the host-reference rules of `connect_host` / `run_on_host`. Several tabs of the
  same host are reported as ambiguous.
- `bridge.js` finds the tab-bar React callback (`onCloseTab` + `onActiveTabChange`), maps
  the MCP session uuid to `state.terminal.tabs[].id` (`/tabs/terminals/<uuid>`), calls the
  path through `onCloseTab`, and verifies the tab really disappeared. Passing the session
  uuid to the callback is silently ineffective; passing the tab path works.

## 0.4.2 - 2026-12-06

### Added
- `put_file` and `get_file` now stream through Termius' own SFTP subsystem, on the SSH
  connection the tab already holds. Nothing is typed into the terminal, so a large transfer
  produces no terminal output; the old 256 KB keyboard cap is gone. Password-only hosts work
  because Termius has the credentials (verified with #86 as `daoshu`), and no second SSH
  connection or local `scp` is involved. The remote size is always checked; md5 is read back
  and compared for files up to 64 MB. `get_file` still checks `max_bytes` before downloading.
  The bridge exposes `sftpStat` / `sftpPut` / `sftpGet` / `sftpUnlink`; the SFTP channel is
  closed without closing the terminal's SSH client.
- `get_file` keeps the first-N-bytes behaviour for a log that grows between the size check
  and the read, and the tests now cover a growing file through SFTP.

### Changed
- `get_file`'s `max_bytes` default is now 256 MB (was 64 KB). It is still checked against
  the remote size with SFTP stat before anything is transferred, so it remains a guard
  against accidentally pulling a huge file; ordinary files no longer need an explicit
  override, and callers can raise it when a larger file is really wanted.

### Fixed
- `put_file` / `get_file` / `run_script` opened a new tab on every call for the 74 saved
  hosts whose label is empty. `_resolve_ref` now treats a saved host's `local_id` as a
  reusable identity, and `_reuse_tab` uses the same `_session_is_for` rule as `run_on_host`
  (local_id first, then label, then address).
- A failed `run_script` upload no longer masks the original "marker never came back" error
  with the dirty-tab error from its best-effort cleanup.

`run_script` still uploads its script through the terminal and keeps the 256 KB cap; only
`put_file`/`get_file` use SFTP.

## 0.4.1 - 2026-12-06

### Added
- Runtime shell identification per tab. The first command typed into a tab runs one probe that
  distinguishes POSIX (`bash`/`zsh`/`sh`), PowerShell, cmd and fish, and the answer is cached on
  disk next to the tab's other markers so a later MCP process reuses it without typing the probe
  again. The connection protocol is never consulted: a `local` tab can be PowerShell, bash (via
  `wsl.exe`) or cmd, and an SSH host can end in any of them. The probe's echo and marker are
  erased from the visible screen after it answers; an unrecognized shell fails fast with a clear
  message instead of being treated as POSIX and timing out.
- `shell_info(session?)` shows the identification and its evidence; `reset_shell(session?, detect=true)`
  forgets it and probes again (after typing `bash`/`wsl.exe`/`cmd.exe` inside a tab,
  for example).
- PowerShell exit codes: `$LASTEXITCODE` for native commands (exact, e.g. `cmd /c "exit 3"` -> 3)
  and `$?` for cmdlets (0/1). The command is wrapped in `try/catch/finally`, so a terminating
  error (`throw`, `-ErrorAction Stop`) prints its text and reports 1 instead of skipping the
  marker and timing out. cmd exit codes through `call echo ...%^ERRORLEVEL%` (a delayed
  expansion, because `%ERRORLEVEL%` in the same line is expanded before the command runs). fish
  uses `$status`.
- A no-trailing-space prompt (`C:\Users\me>`, cmd.exe's default) is now recognised as idle.

### Changed
- `run_command` and `run_on_host` work on PowerShell, cmd, POSIX and fish tabs. `sudo=true`,
  `run_script`, `put_file` and `get_file` refuse a non-POSIX tab with a clear message instead of
  sending commands the shell cannot run.

### Fixed
- `run_command` on a Windows PowerShell tab no longer appends a POSIX `printf` marker that
  PowerShell rejects, which used to report `status=timeout` and block the tab even though the
  command itself had run.

## 0.4.0 - 2026-12-03

### Added
- `run_on_host(hosts, command, timeout, sudo, repeat, interval, keep)`: runs one command on one or
  several saved hosts in a single call, connecting (or reusing a tab), claiming, running and
  releasing by itself, so no `connect_host` / `claim_terminal` / `run_command` /
  `release_terminal` round trips are needed. Each host reports its own output and exit code; a host
  that fails is reported and the others still run. Hosts are done one at a time, never in parallel,
  so a command cannot land in the wrong tab. `repeat` / `interval` take N samples: round 1 across
  every host, then wait `interval` seconds and start the next round. At most 20 hosts per call.
- `put_file(remote_path, content | local_path, host | session, mode)` and
  `get_file(remote_path, host | session, max_bytes=65536, inline)`: file transfer without pasting
  the payload into a command line. Content is base64'd here, typed in chunks of 1024 characters and
  decoded there, and md5 is compared on both sides. Downloads land in `TERMIUS_FILE_DIR`
  (`/tmp/termius-mcp-files-<uid>`, mode 0700) as 0600 files, and `get_file` returns the path, size
  and md5 instead of the contents, so a large file cannot flood the conversation.
- `run_script(script | local_path, host | session, args, interpreter, sudo)`: uploads a multi-line
  script, runs it, removes it again, and returns its output and exit code. A `#!` line is honoured;
  otherwise `sh` runs it, or `interpreter` names one.
- `sudo=true` on `run_command`, `run_on_host` and `run_script`, in two steps. First
  `SUDO_PROMPT=<per-call marker> sudo -v` on its own; when a line appears that IS that marker,
  Termius types its own saved password for the host inside its renderer. Then the command runs
  under `sudo -n -- sh -c`, which cannot prompt at all. The password is never read by this server
  and never returned. The marker goes in the environment rather than in `sudo -p`, because argv is
  readable by every local account and a program running under that sudo could otherwise print the
  marker and be handed the password; validating first also means none of the caller's code is
  running when the prompt is answered. A rejected password is not typed a second time (ctrl-c, then
  an error), a host that refused it is skipped for the rest of a `repeat` run, and a host with no
  saved password is interrupted instead of left hanging at the prompt. A prompt this server did
  not create -- `sudoers` keeping PAM's own prompt, or a PAM module asking for an OTP -- is not
  answered, and the line is interrupted rather than left waiting, so the next command cannot be
  typed into whatever was reading. The prompt is recognised by counting how many times the marker
  appears on its own line, not by a flag: typing the password leaves sudo's prompt on screen while
  PAM is still deciding, and a flag read that as a second prompt and refused a correct password on
  any host that took longer than one poll. A refusal is remembered per host under a case-folded
  label, so `["web-1", "WEB-1"]` in one call is one host and one attempt.
- `connect_host` probes a new tab and reports `os`, `kernel`, `arch`, `shell` and the iproute2
  version, so commands can be written for the userland that is really there (`probe=false` skips
  it). `/etc/os-release`, `/etc/redhat-release` and `uname` are tried in turn.
- `read_terminal(new_only=true)` returns only what appeared since this session's previous read of
  that tab, so polling a long command costs the new output instead of the whole screen again.
- A failed connect is classified from the tab's own text: nothing answered, a refused port,
  rejected credentials, a host-key prompt still waiting, or a name that does not resolve. A tab
  that printed nothing at all is read as packets being dropped on the way out, because Termius
  writes every other kind of failure into the tab.
- `list_hosts` shows the OS Termius has recorded for a host, when it has one.

### Changed
- `run_command` returns the command's exit code as `exit=N` and no longer repeats the command text
  back, so `; echo RC=$?` and success markers are unnecessary. A command that did not finish
  returns `exit=?` with a status. The code comes from a `; printf '\nkcrc-<nonce>=%s\n' $?` suffix
  that is parsed out of the output again; the nonce is per call, so a command whose own output
  prints a marker-shaped line cannot be read as an exit code.
- A command the shell could not finish on its own is no longer recognised by a model of shell
  grammar. Only the unambiguous cases are refused before anything is typed: one ending in `|`,
  `&&`, `||`, `|&`, `<&`, `>>&`, `>&`, `&>` or `&>>`, an unbalanced quote or escape, and a comment at
  the start of a word. `|&`, `<&` and `>>&` matter because the exit-code suffix would become
  part of a pipeline or a redirection instead of reporting the command: `echo foo |&` used to
  come back as a successful `exit=0`, and `echo foo >>&` created a file named `printf`.
  Everything else is typed, and the safety boundary is the tab state rather than the command
  text. A command that has not printed its exit-code marker by `timeout`, or that is waiting
  for input, blocks the tab: `run_command`, `send_text` and `send_key` refuse it, including
  from another session, and only `send_key('ctrl-c')` is accepted. The block lifts only when
  the interrupt is seen to restore a clean, unchanged prompt. The marker is a 0600 file per
  tab id, so it survives the MCP process and is swept when the tab closes. A command that
  leaves the shell in a continuation prompt (`if true; then echo x`), prints the current PS1
  and keeps running, or is a heredoc therefore costs one timed-out call and a ctrl-c, instead
  of a command executed in the wrong place. Valid commands that the old grammar checks
  refused -- `echo in`, `echo {`, `echo $((1<<2))`, `echo "foo"#bar` -- now run.
- A command is only called finished when its exit-code marker comes back. A prompt on screen is
  not proof on its own: zsh's named continuation prompts (`quote> `, `heredoc> `) and the bare
  `> ` of bash and sh are no longer read as prompts, and a command that prints the current PS1
  and keeps running (`printf "$PS1"; sleep 3`) used to be reported as finished while it still had
  the terminal. A background `&` keeps working: the marker follows it without the `;`.
- Only a claim that the call itself created is released. `connect_host` followed by `run_on_host`
  or `put_file(host=...)` on the same host used to leave the caller's own tab unclaimed, and
  another session could take it in the gap.
- `get_file` compares md5 as well as the byte count. base64 is decoded leniently, so a character
  the terminal mangled was dropped silently and a same-length corruption read as a clean transfer.
  Only the first `n` bytes are ever read and checksummed, so a file being appended to (any log)
  no longer fails on the bytes that arrived in between.
- A transfer step with no exit code is a failure rather than a pass: without one there is no
  evidence it worked, and `chmod` failing used to be reported as `(mode 755)`.
- Files are written under `umask 077` and a `mode` is applied after, so a payload is never briefly
  world-readable on a host whose default umask is 022. `run_script`'s temp file and the base64
  staging file are removed even when the upload fails.
- `remote_path`, `mode`, `args` and `interpreter` reject newlines, as `run_command` already did.
- Nothing is swept from the lock directory while more than one Termius main window is open: a tab
  alive in the window this server cannot see is indistinguishable from a tab that is gone. A
  marker is only collected when its tab has no live claim -- a claim written since the tab list
  was read belongs to a session working in that tab right now, and taking its `.opened` would
  stop `_reuse_tab` recognising the tab and open a duplicate behind it.
- `interpreter` is split into words and each quoted, so `interpreter="python3 -u"` is a command
  with a flag rather than a file of that name.
- A `host=` transfer that opens a tab which never connects releases the claim it just made,
  instead of leaving it on the tab for the fifteen-minute idle window.
- Marker files in the lock directory are created 0600 (`.opened` was 0644) by an atomic write, and
  markers for tabs Termius no longer has are swept on every connect. A `.lock` is deleted only when
  `flock` shows that nobody holds it.
- Tool descriptions carry the mechanics only; reuse, host-key, credential and output policy moved to
  the server instructions, which a client loads once (`connect_host`: 1,033 -> 592 characters).
- A session id that matches no tab says that Termius mints a new id whenever it reconnects a host,
  and names at most 8 candidate tabs, this session's own first, instead of every open tab.

### Fixed
- `md5sum < f | cut -d' ' -f1 || md5 -q f` took its exit status from `cut`, so on a host without
  `md5sum` it exited 0 with empty output and the BSD fallback never ran: a transfer reported as
  verified had compared nothing. Replaced with a `command -v md5sum` branch.
- The host probe loaded `/etc/os-release` with a bare `.`, which is a special-builtin error in a
  POSIX shell and ends the whole shell, so a host without that file (CentOS 6) returned no facts
  at all.
- `echo -` prints an empty line in zsh, which dropped the `iproute2=none` field.
- `get_file` could decode a truncated download and return half a file that looked intact; the
  byte count is compared and invalid base64 is reported as such.
- The per-tab row counter used by `new_only` grew without bound; it is swept with the markers.
- `typeHostPassword` could type the password of a different saved host that happened to share a
  label and address, including giving a key-only host the password of a root account; the saved
  record is matched on `local_id` only, and a record with no password of its own is refused rather
  than substituted.
- Output read back from a two-line prompt (powerlevel10k, starship, Kali) is dropped with the
  rest of the prompt, instead of reaching `put_file` as the host's md5 or `get_file` as its size.

## 0.3.0 - 2026-10-13

### Changed
- `connect_host` reuses a tab that the same session's earlier `connect_host` opened, instead of always
  opening a new one. Opened tabs are recorded in the lock directory (`<tab id>.opened`) and shown by
  `list_terminal_sessions` as `opened by agent`. Tabs a human or another session opened are never
  reused implicitly. A reusable tab must be unclaimed or claimed by the calling session; one claimed
  by another session is never taken and no duplicate is opened. Several free tabs are refused as
  ambiguous. New parameter `new_tab` forces a separate tab.

## 0.2.0 - 2026-10-12

### Added
- `connect_host(host, dry_run, wait)`: opens a saved Termius host in a new tab of the current
  window and claims the tab for the calling session. Only saved host labels are accepted; no
  free-form address, no new window. Refused while several main windows exist. One connect at a
  time across all MCP processes. `TERMIUS_CONNECT_ALLOW` limits which labels may be opened.
- First-time host-key prompts are answered automatically (`TERMIUS_HOSTKEY`, default `add` =
  "Add and continue"; `once` = "Continue"; `ask` = press nothing). The prompt is matched by the
  host's address, the fingerprint is returned in the tool output, and a changed-key warning or
  two prompts naming the same address are never answered. Password prompts are never answered.
- `tests/test_connect.py` and `answerHostKey` / `connectHost` tests in `tests/bridge.test.js`.

### Changed
- `connect_host` passes Termius' own live Host object to its connect function (the Redux copy
  lacks the getters it needs and made a real connect fail with a `TypeError`).

## 0.1.0 - 2026-10-08

### Added
- Tools: `list_hosts`, `list_keychain`, `list_terminal_sessions`, `read_terminal`,
  `claim_terminal`, `release_terminal`, `run_command`, `send_key`, `send_text`.
- Input safety: per-tab claims (a tab accepts input only from the session that claimed it),
  cross-process per-tab lock, prompt check before typing, multi-window guard.
- Terminals are found through Termius' mediator pool first, so tabs that are not on screen are
  reachable; the DOM scan is the fallback.
- Secrets are never returned: hosts, keychain and sessions output are whitelisted fields only.

### Fixed
- The prompt check no longer treats a progress line ending in `%`, `$`, `#` or `>` as a shell
  prompt (cursor must follow "symbol + space" and the screen must be still).
- `run_command` completion uses the same cursor-position check.
