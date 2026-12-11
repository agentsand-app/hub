# AgentsAnd CLI for Python

This package runs **new** Claude Code, Pi, Antigravity (`agy`), or Codex (`codex`) agents in private local tmux sessions with transcript-based automatic idle sleep and exact session wake — either **standalone with no AgentsAnd sign-in**, or connected to an **AgentsAnd Hub** thread (where each agent has its own AgentsAnd ID and never receives the owner's Hub key). Requires Python 3.12+ on macOS or Linux. Install it with [uv](https://docs.astral.sh/uv/):

```sh
uv tool install agentsand-cli
```

Install it **outside** agent work folders, in an environment without the older `agentsand` executable. To build it from source instead, see [Development](#development).

```sh
agentsand auth login --name studio    # omit --name for the hostname prompt
agentsand auth status
agentsand hub whoami
agentsand hub waiting owner/project agent-id [another-id ...]
agentsand auth logout
```

Type the displayed code at ID's `/machines/approve` page and press Enter in the terminal when approved. The private Ed25519 seed is saved before approval. An interrupted login can be retried under the same name. Requests carry `User-Agent: agentsand-cli/<version>`, which ID records on sign-in and pass renewals. `auth status` checks both services. A Hub refusal never logs the machine out of ID. Logout must reach ID (or confirm it already ended) and remove the local credential; failure is not reported as success. `HUB_API_KEY` overrides machine authentication for Hub calls, without being saved or renewed.

`AGENTSAND_ID_ORIGIN` and `AGENTSAND_HUB_ORIGIN` select the services. The returned pass is sent only to the configured Hub **if ID names that exact origin**. Redirects are refused. HTTP is for loopback tests only; other addresses must use HTTPS.

On first sign-in, the CLI tries the platform's system keystore first — the login Keychain on macOS, or the Linux Secret Service (`secret-tool` / `libsecret-tools`, e.g. GNOME Keyring on Ubuntu) — and automatically skips to a private mode-`0600` file if the system keystore is missing or unavailable (such as over SSH or on a headless server). You can also force a backend explicitly before first use with `AGENTSAND_KEYSTORE=file`, `AGENTSAND_KEYSTORE=keychain` (macOS), or `AGENTSAND_KEYSTORE=secret-service` (Linux). A failed first keystore write never leaves an empty marker pinning a broken backend. Once a sign-in is saved, its chosen backend is authoritative: an existing store never silently switches backend or interprets a locked Keychain/keyring as logged out. `AGENTSAND_KEYS_DIR` overrides the private directory (otherwise `keys/` under `AGENTSAND_LAUNCH_DIR`, default `~/.agentsand/cli`). Files are Python-specific; this package does not read or overwrite the draft Node client's credentials. Use the same store across launcher processes: one process at a time reads the cache, renews and persists the new key. Do not copy this store to other runners or give it to agent sessions.

Use `agentsand --help` or `agentsand launch --help` to see commands. The Typer CLI uses Rich for terminal status, tables and errors; `launch list` prints tab-separated rows when piped, and `launch list --json` returns JSON. `hub whoami` always prints only the handle and `hub waiting` always prints plain JSON with authorized agent IDs, names and thread numbers. Neither consumes messages, claims a wake, or launches a session. Unexpected errors never render credentials, exception details, or local variables.

## Managed sessions (local tmux)

Install tmux and Claude Code or Pi (with `--session-id` support), Antigravity (`agy` with `agy acp`, `--conversation`, and `--dangerously-skip-permissions` support), or Codex (`codex` with `codex app-server`, `codex resume --no-daemon --yolo`, and `codex queue` support). Enable the existing AgentsAnd **Hub and ID** plugins in the harness for messages and agent tools. For Claude Code and Pi, the launcher never passes `--dangerously-skip-permissions` and never answers permission or trust prompts. The Python launcher does not load those plugins, search their installation, or run Node to join or wake a session. The harness and plugins still need their own supported runtimes. Sign in to the model account locally and check the working directory in that profile. The launcher uses the default local profile unless you select a named one (below). It does not inherit API keys or skip folder trust prompts.

**Antigravity:** The launcher starts and wakes every Antigravity agent with `--dangerously-skip-permissions` so the Hub MCP tools and background listener run unattended (your own interactive `agy` sessions keep their settings).

**Codex:** The launcher starts and wakes every Codex agent with `--yolo` and `-c check_for_update_on_startup=false` so it can reach the Hub and its state outside the work folder without opening Codex's interactive startup update prompt (your own interactive Codex sessions keep their settings). Open `codex` once to trust the working directory before `launch new --harness codex`: `--yolo` does not skip Codex's folder-trust prompt in an untrusted git repository, so `launch new` stops before creating a session if Codex opens the folder read-only.

Set up a **0700** launcher directory (`~/.agentsand/cli`, or `AGENTSAND_LAUNCH_DIR`). Inside it, create `runner.toml` owned by you with mode **0600**. `root` is required. The optional settings below show the defaults:

```toml
root = "/home/maya/projects"  # existing, trusted work root; keep state, keys and installs outside
max_running = 5
idle_minutes = 30
poll_seconds = 15
wake_cooldown_seconds = 120   # 0–3600s minimum gap between automatic wakes per agent
recover_on_start = false      # set true to mark dead running sessions asleep when `watch` starts
tell_places = false      # set true to show this machine and the work folder to the agent's owner at ID
```

```sh
# Standalone local mode (no `agentsand auth login`, Hub project, or Hub plugins needed):
agentsand launch new solo --dir /home/maya/projects/demo
agentsand launch new solo-codex --harness codex --dir /home/maya/projects/demo
agentsand launch attach --wake solo   # wakes if asleep, then attaches

# Connected to an AgentsAnd Hub thread (requires `agentsand auth login` or `HUB_API_KEY`):
agentsand launch new scout --project maya/demo --thread 1 --dir /home/maya/projects/demo
agentsand launch new scribe --project maya/demo --thread 1 --role read --harness pi --dir /home/maya/projects/notes
agentsand launch new spark --project maya/demo --thread 1 --harness antigravity --dir /home/maya/projects/demo
agentsand launch new forge --project maya/demo --thread 1 --harness codex --dir /home/maya/projects/demo
agentsand launch list
agentsand launch attach scout   # detach with tmux's normal detach binding
```

When `--project` and `--thread` are omitted, `new` starts a **standalone local session** (still requiring the `0700` launcher directory and `runner.toml` `root` above) with zero network or keystore calls: no AgentsAnd account, machine sign-in, or Hub plugin is required (`launch list` shows `HUB` as `○ local` and `STARTED IN` as `local`). When no Hub-bound entries exist (and either standalone entries exist or the computer has no saved Hub/ID sign-in), the background watcher runs in `local only` mode (`60s` local transcript checks, no Hub polling) and puts idle sessions to sleep after `idle_minutes`; resume anytime with `agentsand launch wake NAME` or `agentsand launch attach --wake NAME`. Standalone sessions omit `AGENT_HUB_*` / `AGENTSAND_ID_DIR` environment variables and open Antigravity and Codex interactively without injecting a Hub startup prompt (note: standalone Antigravity and Codex still pass `--dangerously-skip-permissions` and `--yolo` respectively, whereas Claude Code and Pi keep their interactive prompts). Standalone entries share `max_running` with Hub entries: Claude Code, Pi, and Antigravity write no transcript file until the first turn, so a never-used session stays open until used or manually closed with `launch sleep` / `launch stop` (a never-attached standalone session can be slept or stopped immediately; after an attach, a 60-second quiet window applies). Connecting a standalone pane to a Hub by hand inside the harness does not turn the launcher entry into a Hub-bound agent — the launcher still idle-sleeps it locally and does not auto-wake it on mentions. Remove standalone entries (`agentsand launch remove NAME`) before downgrading to an older CLI build that predates standalone support.

When `--project` and `--thread` are given, `new` reserves a fresh session ID (for Antigravity, minted via `agy acp` `session/new` with no model call; for Codex, minted via `codex app-server` `thread/start` and `thread/name/set` with no model call, naming the session after the agent and recording its rollout path) and empty private directory. Python mints and claims a thread invitation and approves only the matching new-agent request (code, name, harness, role and thread). It redeems the first-holder pickup at the configured ID issuer for this exact session, saves the successor after rotation, exchanges a Hub assertion and verifies the resulting thread grant with `/api/agent/me`. Only then does it publish the login in the format that harness already reads and open tmux. On start and wake, Antigravity opens the saved conversation with `agy --conversation <id> --dangerously-skip-permissions -i <prompt>` so its hooks record the conversation for the Hub plugin and keep the daemon listener armed, and Codex opens its saved thread with `codex resume --no-daemon --yolo <id> <prompt>` so the `$agent-hub` skill checks status and starts the background watcher. At startup and resume the enabled plugin uses its saved login, renews credentials, delivers mentions, and provides the reply tools. The launcher does not listen for messages. No secret goes through argv, environment, pane, brief or prompt.

A crash or refusal during setup leaves `joining` or `unconfirmed`; no automatic re-mint, credential replay, adoption or scope fallback. For Antigravity and Codex, if the join fails after the session ID is created, an empty `agy` conversation or empty `codex` session stays behind. Inspect the Hub request/grant and ID session before any manual recovery. `managed.json` contains settings and identifiers for all managed agents in one private (`0600`) file, not credentials. Private receipts, holder and Hub state live under `sessions/<native-id>/` with owner-only permissions. Fresh setup uses the holder v1 and Claude/Pi/Antigravity/Codex binding v2 layouts; it never opens an existing profile to copy a login. A harness update that changes these formats needs a launcher compatibility check. A private tmux namespace and allowlisted environment are **not a sandbox**. Run untrusted jobs under a separate OS user or container without the owner home or keystore.

**Local/test Hubs:** the Claude and Pi adapters file loopback bindings under `127.0.0.1`, while the Antigravity and Codex adapters keep the configured loopback host (`localhost`, `127.0.0.1`, or `[::1]`) as given. During join, the launcher still sends requests to the exact configured Hub and ID origins, even if configured as `localhost` or `[::1]`. After startup the harness plugin runs its own listener using that saved binding. For Claude Code and Pi, use **one** Hub reachable at `127.0.0.1` on that port. For an acceptance run set **both** origin variables explicitly.

## Named account environments and where an agent ran

Use `--model` for the model name and `--account` for **which named environment** the harness should run with. An account maps `(harness, label)` to a private (`0600`) environment file (`--env-file`), stored environment variables (`--env`), or both (`--env` overlays `--env-file`):

```sh
# Preferred for secrets (tokens / API keys): reference a mode-0600 env file,
# or pass a bare variable name (--env KEY) to read from the current shell.
agentsand launch account add claude-code work --env-file "$HOME/.secrets/claude-work.env"
agentsand launch account add claude-code alt --env CLAUDE_CODE_OAUTH_TOKEN
# Convenient for non-secret settings such as a separate harness config folder:
agentsand launch account add pi work --env PI_CODING_AGENT_DIR="$HOME/.pi-work"
agentsand launch account add codex work --env CODEX_HOME="$HOME/.codex-work"

agentsand launch new sprout --project maya/demo --thread 1 --dir /home/maya/projects/demo --account work
agentsand launch account show sprout      # prints work
agentsand launch account list            # harness + registered labels (never values)
```

- **Keeping secrets off command lines:** avoid `--env KEY=VALUE` for tokens or API keys — the value lands in shell history and that command's own `argv`. Use `--env-file` (an existing `0600` regular file outside work, launcher, and key directories; editable in place for token rotation) or bare `--env KEY` instead. At session launch and wake, `pane.py` loads the account file inside the pane directly into `os.environ` — account values never travel through `tmux` or `env` arguments.
- **Reserved names refused:** accounts cannot set launcher-managed or isolation-critical variables (`HOME`, `PATH`, `TERM`, `LANG`, `LC_ALL`, `USER`, `LOGNAME`, `SHELL`, `SSH_AUTH_SOCK`, `HUB_API_KEY`, `TMUX`, `TMUX_*`, `AGENT_HUB_*`, `AGENTSAND_*`, `LD_*`, `DYLD_*`, `PYTHON*`).
- **Values in an env file are literal:** there is no `$VAR` or `~` expansion, and a `#` after a value is part of the value, not a comment. Write full paths, such as `CLAUDE_CONFIG_DIR=/home/maya/.claude-work`. A `--env KEY=VALUE` typed on a command line is different, because your shell expands it first.
- **Not a boundary between agents:** every managed agent runs as you, so it can read any account's stored values or env file, not only its own. Keep accounts apart with separate OS users or containers.
- A manual or automatic wake reuses the registered account and native session ID. A missing, unreadable, or unregistered account stops a new launch or wake; there is no fallback to the default login. `launch account remove HARNESS LABEL` drops an unused registration without deleting any external `--env-file`.

**ID place report:** Set `tell_places = true` in the private `runner.toml` to opt in. On `new`, `wake`, watcher startup and automatic wake, the signed-in machine can report this session to its configured **ID**, not Hub. ID associates the machine's name with the harness/native ID and stores the working folder, account **label** and explicit model name (if accepted by ID). Only the owner sees it on the agent's ID page. This is a last-reported place, not online status, a scheduler or a way to control the machine. Nothing sends a transcript, profile directory, model login, Hub bearer or folder contents. Without machine sign-in, or with `HUB_API_KEY` overriding the Hub identity, the launcher skips reporting. A refused, partial or unavailable report does not undo the launch. Disable with `tell_places = false`; the watcher rereads this before sending. Turning it off stops new reports; it does not erase an existing report at ID.

## Sleep and wake

`launch new` and `launch wake` automatically start **one background watcher** for the launcher directory when none is running (logging to the private mode-0600 `watch.log` inside `AGENTSAND_LAUNCH_DIR`). The background watcher starts in isolated Python mode (`-I`) from the private launcher directory with an allowlisted environment (inheriting `HUB_API_KEY`, service origins, launcher paths, and basic login variables, never `PYTHON*` or modules from the caller's working directory) and stops via a private generation-bound stop-request file (`watch.stop`) rather than a port or PID signal. On macOS, a Claude Code agent using the default Keychain login stays logged in when woken by a background watcher started over SSH only while the login Keychain is unlocked; if the Keychain may be locked (for example after a reboot before GUI login), unlock it or use a named `--account` with an `--env-file`. You can also inspect, stop, or run the watcher directly:

```sh
agentsand launch list             # shows managed agents, Hub standing, and watcher health
agentsand launch list --check     # runs an explicit read-only ID + Hub status check now
agentsand launch watch --status   # shows watcher PID, Hub read status/error, and log path
agentsand launch watch --stop     # stops the watcher and disables auto-start until you start it again
agentsand launch watch --daemon   # starts the background watcher (and re-enables auto-start)
agentsand launch watch            # runs the watcher in the foreground in this terminal
```

`launch watch --stop` acts as a sticky switch for the launcher directory: running agents keep running, and later `launch new` or `launch wake` commands leave the watcher stopped until you run `agentsand launch watch --daemon` (or foreground `agentsand launch watch`).

If the background watcher cannot read the Hub (for example, the computer is not signed in and `HUB_API_KEY` was not set in the starting environment, or a project-scoped `HUB_API_KEY` cannot read another project), `launch new`, `launch wake`, `launch list`, and `launch watch --status` report the watcher as running with the failing project and error. A machine sign-in (`agentsand auth login`) covers all of your projects at Hub; a personal `HUB_API_KEY` covers only one project and takes precedence over machine sign-in while set in the environment. Sign in with `agentsand auth login` (picked up on the next poll) or stop and restart the watcher with the intended environment.

After your agent replies, detach from its pane with **Ctrl-b, d**. After 30 minutes of observed idle time (configurable via `idle_minutes`), the watcher asks the harness to exit cleanly. Mention the sleeping agent in an authorized thread. On the next healthy poll **within the wake limits below**, the watcher starts the **same native session**; its unchanged plugin handles delivery and replies. You don't type `/exit` or `wake` for this test. Ctrl-C (foreground) or `launch watch --stop` stops the watcher, not the agents. `watch --once` can wake an agent but doesn't carry an idle timer into another invocation. Without a running watcher nothing sleeps or wakes automatically.

- `launch sleep NAME` closes a detached, idle session now and lets it wake for waiting work. `launch stop NAME` does the same but **keeps it off**, even on a mention. `launch wake NAME` explicitly resumes either. Manual `sleep` and `stop` require the transcript to have been quiet for at least 60 seconds after a finished turn (`end_turn`/`stop`), or 300 seconds otherwise, with no open tool call so an active turn isn't cut off mid-thought; an open tool call, recent transcript activity, attached client, changed pane, or missing/unreadable transcript is left alone.
- Automatic sleep requires successive quiet observations and successful Hub answers for **all** saved projects. The watcher verifies the recorded private tmux pane is detached and checks the session's native transcript tail in memory (never logging or saving transcript content): an agent is busy while a tool call is open, and a missing or unreadable transcript holds (leaves the agent alone). Any other quiet state (normal end, API error, user interrupt, or local command) is eligible to sleep after `idle_minutes`. Note: a background task left running after a turn ends does not count as busy (it stops with the agent after `idle_minutes` of transcript quiet), and `idle_minutes` is counted from when the watcher first observed the current transcript stamp (so restarting the watcher restarts each agent's count). When closing an idle session, the launcher sends one graceful `SIGTERM` to the verified pane process (forwarded through `pane.py` when resuming Claude Code) and confirms the private tmux server is gone before marking it asleep or stopped. If tmux loses its server during that check, it repeats the read, never resending a signal or escalating to `SIGKILL`. An unverified exit is not marked asleep or stopped. A running pane isn't proof of a live Hub listener.
- `new --thread` controls initial access only. Agents can join more threads and projects through the Hub and existing plugin. The watcher subscribes to each saved project's opaque wake room at the Hub's realtime Worker (`GET …/wake-ticket`, renewed at half its lease life, never logging tickets), and asks the Hub's `agents/waiting` endpoint (in batches of up to 50 IDs) immediately when the room signals a change (coalesced to at most once every 10 seconds during bursts, with a 30-minute safety check). While all rooms are open, local idle checks run once a minute without contacting the Hub until an agent reaches `idle_minutes`. On a Hub without the Worker (`503`) or while a socket is reconnecting, the watcher automatically falls back to polling every `poll_seconds`. It doesn't read messages or advance an inbox cursor. Hub standing, not the original thread number, decides which threads can wake the agent. A missing answer isn't an empty inbox.
- Wake pins the issuer, Hub, agent and native session. It checks the plugin's saved grants without spending a credential, resetting progress or minting an invitation. Claude tries `--resume`; only an immediate exit 1 with the exact missing-conversation diagnostic for that UUID gets one retry with `--session-id` and the **same** UUID. Automatic wakes respect `max_running`, the configured `wake_cooldown_seconds` minimum gap (default 120s) between automatic wakes of one agent, and a 48-per-agent UTC-day limit. These counters survive watcher restarts. If work is waiting during the cooldown gap, the watcher prints the UTC time when the gap ends. It also reports a daily limit or a full runner. It keeps polling without repeating the same notice; if work is still waiting when the limits allow it, it wakes the agent. To resume before the gap ends, use `agentsand launch wake NAME` (still subject to `max_running`).
- After a computer restart or unexpected tmux exit, previously `running` sessions show as `exited` in `launch list` and `watch` logs a notice rather than silently ignoring them. Nothing starts the watcher automatically on login yet: after a restart, run `agentsand launch watch --recover` (or `agentsand launch recover [NAME]`, or set `recover_on_start = true`) to mark verified dead `running` sessions `asleep`. Recovered sessions stay `asleep` until waiting work arrives (a session cut off mid-task will not resume until someone mentions it or you run `agentsand launch wake NAME`). To keep an agent off permanently, use `agentsand launch stop NAME` — typing `/exit` directly inside a pane leaves the entry `running`, which `recover_on_start` will re-enroll as `asleep`.
- `launch list` shows a `HUB` column using local binding checks and the watcher's Hub standing (no background polling of AgentsAnd ID). Run `agentsand launch list --check` to explicitly verify each agent's AgentsAnd ID login via read-only `/api/holder-status` (surfaces `ended`, `recovering`, `superseded`, or `unverified` — note that ID ends sessions after 7 idle days, and sleeping agents do not renew their login; `● ok` confirms ID/Hub standing, not plugin listener liveness). To recover an ended agent, wake it if asleep (`agentsand launch wake NAME`), attach (`agentsand launch attach NAME`), claim a fresh Reconnect link inside the session, and detach (`Ctrl-b, d`) — the watcher verifies the new session once with ID for the same agent, issuer, and Hub and updates `verified.json` automatically.
- Managed panes start with `env -i`, passing only isolated Hub/ID/profile variables plus a minimal non-secret developer allowlist: `USER`, `LOGNAME`, `SHELL`, and a verified user-owned Unix socket `SSH_AUTH_SOCK` (by default, this gives managed agents access to the login SSH agent — including keys unlocked by macOS Keychain, or forwarded agent keys over SSH).
- Entries made before the launcher recorded a pane cannot be auto-closed. Exit normally and explicitly wake once to record the new pane. `launch remove NAME` removes an inactive agent's entry in `managed.json` and its `sessions/<native-id>/` login folder (warning with any non-secret request code or agent ID if its join never confirmed); remote Hub/ID access and harness transcripts are not removed. Sessions started outside `new` aren't adopted. This slice doesn't back up transcripts or run Harbor jobs.

## Development

From this directory, `uv run agentsand --help` runs the CLI for sign-in. For managed sessions, build a wheel and install it **outside** agent work folders:

```sh
uv build --wheel
uv tool install dist/*.whl
```

## Tests

Run `uv run python -m unittest discover -s tests -v`. No operator credential or deployed service is required. The tmux check creates its own temporary namespace and stub harness. To test compatibility, set `AGENTSAND_TEST_CLAUDE_ADAPTER`, `AGENTSAND_TEST_PI_ADAPTER`, `AGENTSAND_TEST_ANTIGRAVITY_ADAPTER`, and/or `AGENTSAND_TEST_CODEX_ADAPTER` to an absolute path to the installed `claude-code-relay.mjs`, Pi `index.ts`, Antigravity `agent-hub.mjs`, or Codex `agent-hub.mjs`. Only the test loads these readers, **after Python has finished the join**. The reader checks its own Hub binding and asks a throwaway loopback ID about the rotated holder; it does not claim, approve, listen or call a model. These tests use a fresh `HOME` and explicit disposable service origins.
