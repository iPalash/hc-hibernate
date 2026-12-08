# hc-hibernate

Hibernate idle coding-agent terminals in `herdr-core` (`hc`) to reclaim RAM, and resume the exact session in place when you return.

Supports **Claude Code** (`claude`), **Antigravity CLI** (`agy`), and **Codex CLI** (`codex`). Built on Python 3 stdlib only (no third-party dependencies).

## How it works

1. Inspects live `hc` terminals, agent status (`OSC 7501`), process-tree RSS, open session identifiers, child processes, child terminals, and visible input boxes.
2. Stores resume metadata directly on the terminal via `hc label` (`hib.kind`, `hib.app`, `hib.state`, `hib.session`, `hib.argv`, `hib.cwd`, `hib.title`, `hib.rss_mb`, `hib.at`) — no external database.
3. Cleanly exits the agent (`/exit` for Claude Code; `ctrl+d` twice for `agy` and `codex`), with a PID- and start-time-verified `SIGTERM` fallback if it hangs.
4. Starts a lightweight placeholder (`hc-hibernate stub`, ~26 MB RSS vs. ~850–1400 MB per live agent + MCP servers) inside the pane's shell:
   - Re-emits `OSC 7501` (`state=<prev_state>:app=<app>`) so `herdr-app`'s sidebar keeps showing the pane as an agent with its icon and unread `done` state.
   - Pressing **Enter** `exec`s the exact resume command (`claude --resume <id>` / `agy --conversation=<id>`) in the original working directory with preserved flags.
   - **Typing a message** (or sending one remotely via `hc send`) resumes the session and delivers that message as the next prompt (`-- <msg>` for Claude, `-i <msg>` for `agy`).

## Install

Requires Python 3.11+ and `hc` on `PATH`.

```sh
git clone https://github.com/iPalash/hc-hibernate.git ~/.local/share/hc-hibernate
ln -sf ~/.local/share/hc-hibernate/hc-hibernate ~/.local/bin/hc-hibernate
```

Verify:

```sh
hc-hibernate status
```

## Usage

```sh
# Read-only status table (idle duration, process-tree RSS, eligibility verdict)
hc-hibernate status
hc-hibernate status --json

# Read-only session summaries (title, last agent reply, last 5 user prompts, git branch, cached by mtime)
hc-hibernate sessions --json

# Dry-run scan (default); prints what would be hibernated
hc-hibernate scan
hc-hibernate scan --idle-minutes 45

# Actually hibernate eligible panes (also re-arms stubs on post-reboot shells)
hc-hibernate scan --apply

# Act on one pane
hc-hibernate hibernate t7
hc-hibernate hibernate t7 --force   # bypass idle threshold, focus, and never-list checks
hc-hibernate wake t7
hc-hibernate wake t7 -m "Continue with the next test"
hc-hibernate wake --all
hc-hibernate forget t7              # clear hib.* labels and stop stub without resuming

# Target a non-default hc session
hc-hibernate --session my-session status
```

## Configuration

Optional TOML file at `~/.config/hc-hibernate/config.toml` (or pass `--config <path>`):

```toml
idle_minutes = 30
transcript_quiet_seconds = 30
busy_cpu_percent = 5.0
quit_timeout_seconds = 12

never_addresses = ["t1"]
never_names = ["ops"]
never_cwds = ["~/work/critical"]

[never_labels]
pinned = "true"
```

You can also exclude any individual pane directly via `hc label`:

```sh
hc label t7 hib.never=true
```

## Safety model

- **Dry-run by default**: `scan` never mutates anything unless `--apply` is passed.
- **Hard guards (never bypassed, even with `--force`)**:
  - Never hibernates `working`, `blocked`, or `error` panes.
  - Never hibernates direct-launched panes without a parent shell (`pid == foreground.pid`), because clean exit closes the terminal in `hc`.
  - Never hibernates panes with live child terminals (`parent == address`).
  - Never hibernates panes with busy descendant processes (`%CPU >= busy_cpu_percent` or active shells/builds/dev servers beyond idle MCP helpers).
  - Never hibernates panes with an unsent draft in their input box (checked via `hc read`, distinguishing real drafts from empty placeholder hints).
  - Never hibernates without a verified session/conversation ID.
- **TOCTOU re-check**: All guards and the foreground PID are re-checked immediately before writing labels and quitting.
- **Strict process signaling**: Never uses `pkill`, `killall`, or pattern-based killing. Fallback `SIGTERM` is sent only after re-verifying both `hc get` foreground PID and OS process start time (`ps -o lstart=`).
- **No `<hc>` tag injection**: Strips `HC_TERMINAL_ID`, `HC_TERMINAL_SOCKET`, and `HC_SCOPE` on every `hc` invocation so `hc send` never wraps commands in `<hc from="...">` tags.
- **No secret leakage**: Process inspection uses `ps -axo pid=,ppid=,rss=,pcpu=,state=,comm=` and never prints full process command lines or environment dumps.
- **Post-reboot recovery**: If `hc` restarts a kept terminal into a fresh shell while `hib.*` labels remain on the pane, `scan --apply` re-arms the stub and `wake` resumes directly from the shell.

## OSC 7501 behavior in `hc`

Verified against `hc 0.1.22`:

- Emitting `\x1b]7501;state=<idle|done>:app=<app>\x1b\\` from the running stub keeps `reported: true` and `status: {app, state}` live on the terminal, so `herdr-app`'s agent list continues showing the pane with its original app icon and unread `done` indicator.
- Emitting `\x1b]2;💤 <title>\x07` updates the terminal title to show its hibernated state and restores the original title upon wake.

## Optional `herdr-app` mod (Hibernate tab)

`mods/hibernate/` is a full-tab dashboard mod for `herdr-app` that works directly inside the shipped `main` layout without cloning or modifying layouts:

- **Click-to-wake (even while hidden)**: a 1-second `cx.timer` checks `focused()` while the Hibernate tab is in the background, guarded by a shared wake lock (`hc_hibernate.wake_locks`) so only one copy wakes a pane across tabs/layouts/windows.
- **Auto-hibernate toggle (`auto: on/off`)**: persisted in shared state (default off), runs `hc-hibernate --idle-minutes <N> scan --apply` every `interval_minutes` with a shared scan lock (`hc_hibernate.scan_lock`). Configure `interval_minutes` (default `15`) and `idle_minutes` (default `30`) in `mod.json` `props` (or on `tab.new` `props`).
- **Full-tab view**: shows the `auto` toggle with interval/idle settings, last scan time & result, total MB freed, and one row per `💤` pane (title, space/tab, hibernated time, MB freed, Focus link, and Wake button).
- **Palette & key commands**: `Open Hibernate tab`, `hibernate.hibernate_focused`, `hibernate.wake_focused`, `hibernate.wake_all`, `hibernate.scan_apply`, `hibernate.toggle_auto`.

Validate without installing:

```sh
herdr-app check mods/hibernate
```

Install as plain files (so macOS FSEvents hot-reloads edits) and open as a tab:

```sh
hc-hibernate install-mod
herdr-app do tab.new '{"name":"Hibernate","mod":"hibernate"}'
```

## Optional `herdr-app` mod (Agents board + Cmd-K session search)

`mods/agent-board/` provides both an **Agents** board tab and a **Cmd-K** fuzzy session search overlay powered by `hc-hibernate sessions --json`:

- **Agents tab**: one card per agent (live and `💤` hibernated), sorted by most recent activity, with status dot, session title, `space · tab`, branch, last agent reply (2 lines), last user prompt (1 line), relative activity time, state/space filter chips, and click-to-focus (auto-wakes `💤` panes via `mods/hibernate`). Refreshes every 10 s and immediately when the tab becomes visible.
- **Cmd-K search overlay**: fuzzy searches across title, last agent reply, last 5 user prompts, `space · tab`, and `cwd`/branch; ranks by match quality then recency; displays the matched field with highlighted text (`↑/↓`, `Enter` to focus, `Esc` to close).

Validate without installing:

```sh
herdr-app check mods/agent-board
```

Install as plain files, merge `mods/agent-board/keys.json` (`"cmd-k": "mod.open:agent-board"` under `"global"`) into `~/.config/herdr-app/keys.json`, and open the tab:

```sh
hc-hibernate install-mod --mod agent-board
herdr-app do tab.new '{"name":"Agents","mod":"agent-board"}'
```

Optional keybinding in `~/.config/herdr-app/keys.json`:

```json
{
  "terminal": {
    "cmd-shift-h": "hibernate.hibernate_focused"
  }
}
```

## Tests

All tests run in isolated `HC_SESSION=hibe2e-*` cores and clean up on exit:

```sh
# Fast unit tests + isolated fake-agent lifecycle
python3 tests/test_unit.py

# Real-agent E2E (Claude Code + Antigravity CLI) in an isolated hc core
python3 tests/test_e2e.py
```

See [docs/e2e-2026-12-02.md](docs/e2e-2026-12-02.md) for the recorded test output.

## Prior art

Inspired by [`bengemine/herdr-hibernate`](https://github.com/bengemine/herdr-hibernate) (MIT), which hibernates idle agents in the older `herdr` TUI server on Linux/WSL. `hc-hibernate` borrows its safety principles (dry-run default, transcript-quiet check, re-check before quitting, post-reboot re-arm) while targeting `herdr-core` (`hc`), macOS, Claude Code, and Antigravity CLI natively.
