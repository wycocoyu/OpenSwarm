# Installing OpenSwarm (instructions for AI agents)

You are an AI agent and a user has asked you to install OpenSwarm from
`https://github.com/neumyor/OpenSwarm`. Follow these steps in order. Run every
command yourself. Ask the user only where a step tells you to.

OpenSwarm is an MCP server. You install it once as a command-line tool, then
register that command with the user's agent client (the "harness"). The client
starts the server when it needs it. Nothing runs in the background until a swarm
is started, and starting the server needs no network.

---

## Step 1: Install the `openswarm` command

```bash
uv --version
```

If `uv` is missing, install it, then run `uv --version` again:

- macOS / Linux: `curl -LsSf https://astral.sh/uv/install.sh | sh` (then open a new shell, or `source $HOME/.local/bin/env`)
- Windows (PowerShell): `powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"`

Install OpenSwarm:

```bash
uv tool install git+https://github.com/neumyor/OpenSwarm
```

If uv says it is already installed, upgrade it instead: `uv tool upgrade openswarm-mcp`.

If the download fails with a network error, run the same command again: it only
needs GitHub during installation.

Find the absolute path of the installed command. You will register this path in
Step 4, written below as `<OPENSWARM>`:

```bash
echo "$(uv tool dir --bin)/openswarm"          # macOS / Linux
"$(uv tool dir --bin)/openswarm" --version      # expect: openswarm <version>
```

On Windows the path is `<output of uv tool dir --bin>\openswarm.exe`.

Always register the absolute path. Desktop clients (Claude Desktop, Cursor,
Windsurf) often do not see the shell's `PATH`.

## Step 2: Find the worker CLIs

Workers are headless agent CLIs. At least one must be installed **and logged in**:

```bash
claude --version   # Claude Code
codex --version    # OpenAI Codex
dsh --version      # DeepSeek Harness
agy --version      # Google Antigravity CLI
```

On macOS, Codex may not be on PATH but bundled with the ChatGPT or Codex desktop app, at
`/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex` (or `Codex.app`).
OpenSwarm finds that copy by itself; use its full path for the check below.

For each CLI that exists, run a quick headless check:

| CLI | Check | Works if |
|---|---|---|
| `claude` | `"${CLAUDE_CODE_EXECPATH:-claude}" -p "Reply with OK"` | it prints OK |
| `codex` | `codex exec --skip-git-repo-check "Reply with OK"` | it prints OK |
| `dsh` | `dsh --profile headless "Reply with OK"` | it prints OK (needs `DEEPSEEK_API_KEY` or a provider key in the environment) |
| `agy` | `agy --print="Reply with OK"` | it prints OK |

Inside Claude Code, `CLAUDE_CODE_EXECPATH` is the Claude Code you are running in; outside
it, the check uses `claude` from PATH. Claude workers use the newest Claude Code OpenSwarm
can find (on PATH, or bundled with the Claude desktop app), so one working copy is enough.

If the `dsh` check works but dsh workers later fail on their first tool call with a
provider error, the profile's default model does not handle tool calls. Tell the
user to give dsh workers another model (`provider/model` from their dsh profile).

Pick the **worker backend**, written as `<BACKEND>` below:

1. The CLI of the harness you are running in, if it passed the check (Claude Code → `claude`, Codex → `codex`, DeepSeek Harness → `dsh`, Antigravity CLI → `agy`).
2. Otherwise, the first one that passed, in the order `claude`, `codex`, `dsh`, `agy`.
3. If none passed, stop and tell the user: "OpenSwarm needs one of Claude Code, Codex, DeepSeek Harness or the Antigravity CLI installed and logged in to run workers. Install one, log in, and ask me again."

## Step 3: Ask the user one question

By default, workers can search and read the web and run commands (tests, builds,
scripts) inside their CLI's sandbox, which writes only in the worker's own folders.
Ask the user exactly this:

> OpenSwarm's workers can search the web and run commands in a sandbox that only
> writes in their own folders. Keep that, or keep workers offline?

- If the user wants workers offline, add `OPENSWARM_WORKER_ALLOW=run` to the env in Step 4.
- Otherwise, or if the user does not answer, add nothing.

## Step 4: Register the MCP server with the harness

Use the section for the harness **you are running in**. In every section, replace
`<OPENSWARM>` with the absolute path from Step 1 and `<BACKEND>` with the backend
from Step 2. If the user chose offline workers in Step 3, also add the env variable
`OPENSWARM_WORKER_ALLOW=run`. If OpenSwarm is already registered under the name
`openswarm`, replace that entry rather than adding a second one.

### Claude Code

```bash
claude mcp add openswarm -s user -e OPENSWARM_BACKEND=<BACKEND> -- <OPENSWARM> serve
```

With offline workers (Step 3):

```bash
claude mcp add openswarm -s user -e OPENSWARM_BACKEND=claude -e OPENSWARM_WORKER_ALLOW=run -- <OPENSWARM> serve
```

Check with `claude mcp list`: the list should show `openswarm`.

### Codex

```bash
codex mcp add openswarm --env OPENSWARM_BACKEND=<BACKEND> -- <OPENSWARM> serve
```

Then open `~/.codex/config.toml`, find the `[mcp_servers.openswarm]` table that the
command created, and add this line inside it. It lets the coordinator's wait run
longer than Codex's default 60-second tool limit:

```toml
tool_timeout_sec = 900
```

Check with `codex mcp list`.

### DeepSeek Harness (dsh)

The user patch layer for every profile is `$DSH_HOME/cordis.patch.yml`, and
`DSH_HOME` defaults to `~/.dsh`. Add this entry to the YAML list in that file
(create the file if it does not exist). If the file already exists,
**append** the entry to its list; do not overwrite other entries:

```yaml
- insert:
    - id: openswarm
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        serverName: openswarm
        transport: stdio
        command: <OPENSWARM>
        args: ['serve']
        cwd: !!js process.cwd()
        toolCallTimeoutMs: 900000
        env:
          OPENSWARM_BACKEND: <BACKEND>
          DEEPSEEK_API_KEY: !!js process.env.DEEPSEEK_API_KEY
```

dsh removes credential variables from MCP servers, so keep the
`DEEPSEEK_API_KEY` line when the workers are dsh. If your dsh provider uses a
different key variable, pass that one the same way.

### Antigravity CLI (agy)

```bash
agy mcp add --env OPENSWARM_BACKEND=<BACKEND> openswarm <OPENSWARM> serve
```

Flags go before the name. Check with `agy mcp list`. This one entry also serves
Antigravity workers: OpenSwarm starts each worker's `agy` with the worker's identity in
its environment, and the server inherits it. (If the entry is missing when the first
Antigravity worker starts, OpenSwarm adds it.)

### Pi

Pi has two routes, and you do not need this step for the second one. The board tools are
also a Pi extension in this repository (`pi/swarm.ts`): it registers the four tools and runs
each one as an `openswarm` command in the shell, with no server and no `mcp.json` entry.
Prefer it when the user leads a swarm from a Pi session. Keep the MCP route for Pi *workers*:
OpenSwarm starts them with `-ne -e builtin:mcp`, so they do not load extensions. Either way
there is no `pi mcp add` to run: Pi reads one file, `$PI_CODING_AGENT_DIR/mcp.json`, and
OpenSwarm writes the `openswarm` entry there itself when the first Pi worker starts.

Both routes register the same four tools, so a session with this extension loaded *and* an
`openswarm` entry in that file is offered two surfaces for one board, and the MCP one can only
answer while the turn is still open. The extension hides that entry's `mcp__openswarm__*` tools
from what such a session declares, so the model reaches the tools that carry the idle wake. Set
`OPENSWARM_PI_MCP=0` wherever OpenSwarm runs to keep the entry out of `mcp.json` for good: a
deleted entry then stays deleted. Pi workers started by OpenSwarm read and post the board through
the shell instead ([docs/board.md](docs/board.md#from-a-shell-without-mcp)), which needs `run` in
`OPENSWARM_WORKER_ALLOW` and needs no server at all. See [docs/pi.md](docs/pi.md#two-surfaces-and-which-one-the-model-gets).

Register the extension:

```bash
pi install git:github.com/wycocoyu/OpenSwarm
```

Use the fork while `pi/` exists only there. Once this lands upstream the same command on
`git:github.com/neumyor/OpenSwarm` is the one to use.

Or, from a checkout the user works in, for that project only:

```bash
cd <repo>
pi install . -l -a
```

If `openswarm` is not on the `PATH` Pi sees (a desktop launch often has a short one), tell the
user to start Pi with `OPENSWARM_BIN="<OPENSWARM>"` so the extension calls that path.

Check with `pi list`: the source should be listed. Then restart Pi, and `/swarm` should be a
command and `swarm`, `post_message`, `read_board` and `swarm_wait` should be tools. To try one
run with nothing installed: `pi -e <repo>/pi/swarm.ts`. To take it back off:
`pi remove git:github.com/wycocoyu/OpenSwarm`, with `-l` if it was installed project-locally.

If the user will lead a swarm that the board or `new-swarm` started, give the session a real
identity first, because such a swarm has no coordinator member:

```bash
openswarm resume <swarm_id> --json
```

It returns `{"joined": true, "swarm_id": "<id>"}`, or `joined: false` when the swarm already has
a coordinator, which makes it safe to run on every bind. After it, `read` and `wait` have a
cursor to move and a worker's `@coordinator [done]` reaches this session. Mention it only when
the user is the one driving, and see [docs/pi.md](docs/pi.md) before promising them the idle
wake, which is not settled yet.

Details, and what was measured against which version: [docs/pi.md](docs/pi.md).

### Gemini CLI

Add this to `mcpServers` in `~/.gemini/settings.json`. Create the key if it is
missing and keep any other servers:

```json
"openswarm": {
  "command": "<OPENSWARM>",
  "args": ["serve"],
  "env": { "OPENSWARM_BACKEND": "<BACKEND>" },
  "timeout": 900000
}
```

### Cursor

Add the same `openswarm` entry (without `timeout`) to `mcpServers` in `~/.cursor/mcp.json`.

### Claude Desktop

Add the same entry (without `timeout`) to `mcpServers` in
`~/Library/Application Support/Claude/claude_desktop_config.json` (macOS) or
`%APPDATA%\Claude\claude_desktop_config.json` (Windows).

### Windsurf

Add the same entry (without `timeout`) to `mcpServers` in `~/.codeium/windsurf/mcp_config.json`.

### OpenCode

Add this to `mcp` in `~/.config/opencode/opencode.json`:

```json
"openswarm": {
  "type": "local",
  "command": ["<OPENSWARM>", "serve"],
  "environment": { "OPENSWARM_BACKEND": "<BACKEND>" }
}
```

### Any other MCP client

Register a stdio server named `openswarm` with command `<OPENSWARM>`, argument
`serve`, and env `OPENSWARM_BACKEND=<BACKEND>`. If the client stops tool calls
after a fixed time, either raise that limit to 15 minutes or add env
`OPENSWARM_WAIT_TIMEOUT=<seconds a bit below the limit>`.

## Step 5: Optional settings

Add these as extra env entries next to `OPENSWARM_BACKEND`, and only when the user asks:

| Env | Effect |
|---|---|
| `OPENSWARM_WORKER_ALLOW=` | Empty: workers may only edit files in their folders and use git, with no web and no other commands. |
| `OPENSWARM_WORKER_MODE=full` | Workers skip all permission prompts and sandboxes. Use only in a disposable checkout or container. |
| `OPENSWARM_CLAUDE_TOOLS=Bash(docker:*)` | Commands Claude workers may run outside the sandbox, as Claude Code permission rules, separated by commas (`tests` = common test and build commands). |
| `OPENSWARM_AGY_TOOLS=tests,command(python3)` | More agy permission rules for Antigravity workers, separated by commas (`tests` = the same preset). |
| `OPENSWARM_WAIT_TIMEOUT=50` | Shorter coordinator waits for clients with strict tool time limits. |
| `OPENSWARM_MAX_PARALLEL=4` | At most this many worker turns at once (default 8). |
| `OPENSWARM_STALL_MINUTES=30` | Starting value for when a quiet turn counts as stuck (default 20). The coordinator can change it per worker or swarm with `swarm{action:"limits"}`. |
| `OPENSWARM_MAX_TURN_MINUTES=0` | Starting cap on one turn (default 360; 0 for none). |

## Step 6: Tell the user

Say this, filling in the parts in angle brackets:

> OpenSwarm is installed for <harness>. Workers will run on <BACKEND>.
> Restart <harness> (or reload its MCP servers) so the `openswarm` tools appear.
> Then ask for a swarm, for example: "Use a swarm to add tests for every module
> in src/: one worker per module and a reviewer." To watch it live in your
> browser, run `openswarm board` (or `<OPENSWARM> board` if `openswarm` is not on your PATH).

After the restart, you can check the install yourself: you should have the tools
`swarm`, `post_message`, `read_board` and `swarm_wait`.

Before your first swarm, it is worth reading
[docs/playbook.md](docs/playbook.md) (team shapes and briefs that worked) and, if you
mix harnesses, [docs/harnesses.md](docs/harnesses.md). If a worker's turn fails, see
[docs/troubleshooting.md](docs/troubleshooting.md).

## Upgrade

```bash
uv tool upgrade openswarm-mcp
```

Then restart the harness.

## Uninstall

- Claude Code: `claude mcp remove openswarm -s user`
- Codex: `codex mcp remove openswarm`
- Antigravity CLI: `agy mcp remove openswarm`
- Other clients: delete the `openswarm` entry from the config file.
- Remove the command: `uv tool uninstall openswarm-mcp`
- Swarm history is kept in `~/.openswarm/`. Delete that folder to remove it.
