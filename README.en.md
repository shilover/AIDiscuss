# AIDiscuss

[中文](README.md) | English

A multi-model design-discussion tool. Given a single feature change in a project, it
organizes several AI roles to discuss it against the **real code**, then produces a
reviewable, actionable implementation plan. Once you approve it, one model can write the
code while a model from a different vendor reviews it.

Two transports are supported and can be mixed per model:

- **`cli` (default)** - calls the CLIs already logged in on this machine, **no API key required**
- **`api`** - calls cloud APIs (requires keys)

## Model endpoints

| Alias | Channel | Notes |
| --- | --- | --- |
| `claude` | Claude Code CLI | `claude -p` |
| `codex` | Codex CLI | `codex exec`; falls back to the binary bundled with the Codex desktop app |
| `deepseek` | dsh | `@deepseek-ai/dsh` |
| `gemini` | **agy** | Antigravity, defaults to `gemini-3.8-flash-high` |
| `sonnet` | **agy** | `claude-sonnet-4-6` |
| `opus` | **agy** | `claude-opus-4-6-thinking` |
| `gpt` | **agy** | `gpt-oss-120b-medium` |
| `local` | Ollama etc. on this computer | see [Local models](#local-models) |

> `agy` is the Antigravity CLI: one harness exposing Gemini / Claude / GPT behind a
> `--model` switch. No separate per-vendor CLI installs are needed.

You do not need all of them: **one working model is enough to run**, and two or more vendors
are what make the cross-checking worthwhile.

## Roles

| Role | Default model | Responsibility |
| --- | --- | --- |
| scout | deepseek | pick relevant files from the file list |
| architect | claude | target structure, interfaces and data changes |
| implementer | deepseek | per-file change list, compatibility |
| skeptic | **gemini** | **counterexamples only** - proposes nothing, concludes nothing; accepts several models |
| tester | deepseek | test cases and pass criteria |
| host | deepseek | decide convergence, surface unresolved disagreements |
| judge | claude | adjudicate disagreements, rule on counterexamples, final plan |
| splitter | claude | split the plan into tasks (`split`) |
| coder | deepseek | write code (`execute`); must be the dsh, codex or claude CLI |
| reviewer | claude | review code (`execute`); must be a different vendor from the coder; accepts several models |

Design intent: **proposers (claude/deepseek) and the reviewer (gemini) come from different
model families**, which avoids self-agreement; Gemini only does narrow work and never
adjudicates.

These are the defaults before you run `setup`. `setup` reassigns roles to the models that
actually work on your machine and writes them to `.env`. With two or more vendors, two of them
each propose a design and **critique each other**; review goes to vendors other than the coder,
two at most.

**Any role can be moved** to another model that works on this computer. For one run: open
**谁来做什么** in the GUI, or pass `--role`. For good: edit `.env`:

```
ROLE_ARCHITECT=sonnet     # use agy's Claude
ROLE_JUDGE=opus           # stronger adjudication
ROLE_SKEPTIC=codex,deepseek   # both critique; findings are merged and labelled
ROLE_REVIEWER=codex,claude    # both review; a blocking issue from either must be fixed
```

## Quick start

Requirements: Python 3.11+, git, and at least one of `claude`, `codex`, `dsh`, `agy` logged in.
The repository can live in any directory.

```powershell
# Windows, from this repository
powershell -ExecutionPolicy Bypass -File skills\install.ps1
```

```bash
# macOS / Linux
bash skills/install.sh
```

The installer creates `.venv`, installs dependencies, registers the skill, then probes which
models work and assigns roles. Re-run it after changing machine, directory or account.

Then, from any directory:

```powershell
$aid = "$HOME\.agents\skills\aidiscuss\scripts\aidiscuss.cmd"

& $aid discuss --repo . --file requirement.md   # 1. discuss; prints the session directory
& $aid split   --session <session> --check "npm test" --setup "npm ci"   # 2. split into tasks
& $aid approve --session <session>              # 3. read it, then type yes
& $aid execute --session <session>              # 4. code, check, review
```

Stop after step 1 if you only want a plan.

### Different machine, different accounts

| Situation | What to do |
| --- | --- |
| Changed account, or a model stopped working | `setup` calls every model for real and reassigns roles; `--dry-run` only shows the result |
| CLI installed somewhere unusual | set the full path in `.env`: `CLAUDE_PATH`, `CODEX_PATH`, `DSH_PATH`, `AGY_PATH` |
| API key but no CLI | put the key in `.env` and run `setup`; it can discuss and review but not write code |
| Only one vendor | discussions work; add `--allow-same-family` to `execute`, with less reliable review |

Accounts and keys live only in each CLI's own login state and your local `.env`, which is
git-ignored. Leave out `.env` and `sessions/` when you share the folder.

On macOS / Linux set an alias and read `& $aid` below as `aid`:

```bash
alias aid="$HOME/.agents/skills/aidiscuss/scripts/aidiscuss.sh"
aid discuss --repo . --file requirement.md
```

## Supported systems

The goal is full support for Windows, macOS and Linux from one code base. Every push installs with the
scripts and runs the four suites on all three (Python 3.11 and 3.15). Those tests use fake models, so real
models are verified separately:

| | Windows | macOS | Linux |
| --- | --- | --- | --- |
| Installer, automated tests | ✅ passing | ✅ passing | ✅ passing |
| Discuss, code, review with real models | ✅ works | untested | untested |
| Several computers | ✅ two instances on one machine, real models | fake models only | fake models only |
| Codex images, ComfyUI | ✅ tested | untested | untested |

Planned:

1. Log in to `codex`, `claude` and `dsh` on real macOS and Linux machines and run one full discussion and
   execution on each.
2. Confirm on macOS and Linux that discussions are read-only and shared models cannot read local files. Each
   CLI sandboxes differently per system, so the Windows results do not carry over.
3. Connect two real computers, including across different systems.
4. Headless Linux servers: an easy way to open the GUI from another computer. For now, forward the port over SSH.
5. ComfyUI and local music models on macOS and Linux.

## GUI

```powershell
& $aid gui
```

Opens a page in your browser that only this computer can reach. Use it to start work, follow progress, approve lists, read changes written by others, pick assets, and connect with other computers. Work started from the command line shows up there too. The interface is in Chinese.

## Working across computers

This is mainly for making **your own computers** work together. You can also connect with project partners you trust. They and the host can see the requirements and code you send.

1. One computer hosts (**自己开房间**). Paste its invite code on the others and join (**加入**).
2. Tick what to share under **共享我的模型**. Nothing is shared by default.
3. The room shows who is online, what each computer shares, what is busy, and everyone's progress.

### Accounts are for their owner only

The terms of Claude, ChatGPT (Codex), DeepSeek and similar services do not allow making a personal account available to someone else, and running a friend's requests on your account counts. So:

| Who is in the room | What you can share |
| --- | --- |
| Only your own computers | Everything. First tick **房间里全是我自己的电脑** ("every computer in this room is mine"); you confirm again in each new room |
| Other people | Local models; your own API, if the provider's terms allow it |
| Other people, each using their own account | Use the cluster below: everyone signs in to their own account, works on their own computer, and accepts each task by hand |

For your own use too: do not use several accounts to get around usage limits, do not keep several computers running flat out for long periods, and check that the provider supports your region. Terms change, so check the official sites; this is our reading, not legal advice.

**Connecting**: only the host has to be reachable, on TCP port 8765 by default, however many people join.

| Situation | What to do |
| --- | --- |
| Same LAN | Use the invite code as is; allow it if Windows Firewall asks the first time |
| Different networks | The host forwards that TCP port on their router and enters their public IP before hosting, or everyone uses a virtual LAN such as Tailscale |

### Three ways to work together

| | Basic: join the discussion | Middle: help write code | Advanced: cluster |
| --- | --- | --- | --- |
| What the other side does | proposes, challenges, reviews | sends back edited files | codes, runs checks and pushes a branch on their own computer |
| What they prepare | a shared model | a shared model | a registered **workspace (工位)**: local repo, coding model, check commands, common git remote |
| What they can reach | only the text you send | only the files in the task | the whole repository |
| How to use it | pick under **谁来参加**, or `--role skeptic=Alex/codex` | `--team auto` or `--team Alex/codex` | same, plus `--remote origin` |

For the last two, the split step is told what each online member can do and proposes who does each task; the assignment is written in the list you approve. Tasks that do not depend on each other and touch different files run at the same time.

Whoever writes the code, changes land in the initiator's isolated directory and go through the same steps: scope check -> you read the change -> check commands -> review by another vendor -> commit to a separate branch. Nothing is merged into your branch.

- **You read other people's code before it runs**, because the check commands execute it on your computer.
- **Registering a workspace amounts to letting others run code on your computer**: your model edits the repo according to their task, then your check commands run. Only do this for people you fully trust.
- **A workspace that codes with an account never accepts work automatically** unless you confirmed that every computer is yours; you approve each task.
- The cluster pushes branches starting with `aidiscuss/` to the common remote. Anyone who can read the remote sees them, and they may trigger its CI.
- Room members cannot change `.git*`, hook directories or CI configuration.

### What sharing exposes

- Text models: no file access, commands or internet. Every time you turn sharing on, this is tested with a file containing a code word, and sharing is refused if the model can read it. These abilities cannot be turned off in `agy`, so it cannot be shared.
- Generators: others supply only the description, size and duration. You define the command or workflow.
- By default at most 20 runs per room are done for others. Rework in a workspace is not counted again.
- Codex and Claude include your global instruction file (such as `~/.codex/AGENTS.md`), and others can have the model repeat it; this cannot be turned off. You are warned before sharing if you have one.
- If the requester cancels or drops out, the running model is stopped.

Common secret formats are blocked before sending, but that does not replace checking yourself. Connections use TLS, and the certificate fingerprint is part of the invite code.

## Unattended

Each step can be set to stop asking you. **Everything is off by default.** Tick it under **无人值守** in the GUI, or run `unattended <name> on` in a terminal.

| Setting | When on |
| --- | --- |
| `approve` | task and asset lists are approved automatically |
| `remote_code` | code written by others is run automatically |
| `fallback_local` | your own model takes over when a member drops out or fails |
| `export_assets` | the first asset that passes is picked and copied into the project, never overwriting files |
| `accept_ask` / `accept_code` / `accept_asset` / `accept_task` | requests from others to ask / edit code / generate assets / use your workspace are accepted automatically |
| `rejoin` | returns to the room and restores sharing after a drop or restart; the invite code stays the same |

The four `accept_` settings apply to the current room only and turn off when you leave or change rooms. For models and workspaces that use an account, they only take effect after you confirm that every computer in the room is yours. Keep the GUI open and the computer awake. Lending stops when the run limit is reached, so raise it first for long sessions.

From requirement to finished code:

```powershell
& $aid run --repo . --file requirement.md --check "npm test" --setup "npm ci" --team auto --remote origin
```

Without `approve`, it stops after splitting and waits for you.

## Local models

**Text**: set `LOCAL_MODEL=qwen3:8b` in `.env` (comma-separated for several; the aliases are `local`, `local2`, ...). It uses Ollama on this computer by default; for LM Studio and others set `LOCAL_BASE_URL=http://127.0.0.1:1234/v1`. `setup` detects a running Ollama.

- They can discuss, review, write code (by returning edited files) and be shared.
- Small models vary widely in quality, so no role is assigned to them automatically; set `ROLE_*` yourself.
- Material longer than `LOCAL_CONTEXT` (16384 by default) is an error rather than being silently cut.

**Images and audio**: copy `generators.example.json` to `generators.json` and edit it. ComfyUI and any local model with a command line are supported.

- ComfyUI: start it first. SDXL-type models can use the bundled `workflows/sdxl.json`; set `ckpt_name` to your model file. For other models, export the workflow in API format and replace the values with `{prompt}`, `{width}`, `{height}`, `{seed}`, `{seconds}`.
- `native` is the side length the model is good at, 1024 for SDXL: images are drawn at that size, then scaled to what was asked. SDXL does not understand Chinese; write asset descriptions in English.
- Command line: read the description from `{prompt_file}` and write the result to `{out}`.

## Making assets

When Codex works on your machine, its image generation is available without extra setup.

```powershell
& $aid assets plan    --repo . -r "8 inventory icons, ink wash style"   # or --session <discussion session>
& $aid assets approve --session <session directory>
& $aid assets make    --session <session directory>     # --use Alex/sdxl picks a generator; --only ID --note "brighter" redoes one
& $aid assets export  --session <session directory>     # pick in the GUI first, or with assets pick
```

The program checks size, transparency, blank images, audio duration and clipping, and retries failures up to 3 times. Whether it looks or sounds good is up to you. Check the licence of the model you use before using results commercially.

## Commands

| Command | Description |
| --- | --- |
| `setup` | probe the models on this machine, assign roles, write `.env` |
| `discuss` | run a discussion and produce the plan |
| `split` | split the plan into a task list, `tasks.md` |
| `approve` | a human approves the task list in a terminal; passes directly when the unattended setting `approve` is on |
| `execute` | code, check and review each task; run again to resume |
| `run` | go from discussion to finished code |
| `assets` | make images and audio: `plan`, `approve`, `make`, `pick`, `export`, `generators` |
| `unattended` | show or change the unattended settings |
| `gui` | open the GUI, which is also where rooms are |
| `doctor` | check whether the endpoints actually used are available |
| `models` | show the role -> model -> transport assignment |

`discuss` options:

| Option | Default | Description |
| --- | --- | --- |
| `--repo` | `.` | repository under discussion |
| `--requirement` / `--file` | | requirement text |
| `--rounds` | 3 | max discussion rounds (1-6) |
| `--out` | `sessions/` | output directory |
| `--no-scout` | off | skip LLM file selection, use keyword retrieval only |
| `--role` | | use another model for this run, e.g. `skeptic=Alex/codex`, repeatable; also accepted by `execute` |

## Workflow

```
file selection (scout) -> context pack
round 1: each role states a position independently (mutually invisible, avoids bandwagoning)
round 2+: cross-examination -> host judges convergence
verdict (judge) -> render Markdown plan -> persist to disk
```

### Execution phase

```
split -> approve (human) -> per task: code -> program checks -> review by another vendor -> commit to its own branch
                                        ^-- rework on failure, at most twice, then it stops for you
```

- **Your working tree is untouched**: code is written in `.aidiscuss-wt/` next to the repository
  on branch `aidiscuss/<session time>`; nothing is merged, and nothing is pushed unless you use
  a cluster with `--remote`. `result.md` contains the
  merge and cleanup commands. Change the location with `AIDISCUSS_WORKTREE_ROOT`; do not put
  it in the system temp directory.
- **You supply the check commands**: `--check` is repeatable and all must pass after every task.
  They run directly on your machine, and models cannot add or change them. They also run once
  before any change; if they already fail, execution does not start.
- **Uncommitted files are absent from the isolated directory**: prepare dependencies with
  `--setup "npm ci"`, or use `{repo}` to point at the original repository, for example
  `--check "{repo}\.venv\Scripts\python.exe -m pytest"`.
- **Decided by the program, not by a model**: whether edits stay within the listed files, whether
  checks pass, and whether the model committed on its own.
- **After an interruption or a stop**: run the same `execute` again. It checks and reviews the
  existing changes first and only then asks the model to continue. You may also fix things
  yourself in the isolated directory first; do not commit.
- **A human approves**: in a terminal, in the GUI, or in advance with the unattended setting
  `approve`. Editing the list afterwards requires approving again.
- Each command may take 900 seconds by default; change it with `AIDISCUSS_CHECK_TIMEOUT`.

## Anti-hallucination design

- Every claim must cite a `file:line`; **the system verifies that both the file and the line exist**
- Fabricated citations are dropped and the affected claim is marked `unverified`
- A counterexample only reaches the final plan after the judge rules it `valid`
- Roles may request extra files (`request_context`), which the system satisfies only once,
  so context cannot grow without bound

## CLI transport differences

| | claude | codex | dsh | agy |
| --- | --- | --- | --- | --- |
| prompt delivery | stdin | stdin | temp file | temp file + `-p` |
| system prompt | `--append-system-prompt` | folded into the body | folded into the body | folded into the body |
| result location | JSON `result` | file given by `-o` | stdout | JSON `response` |
| model selection | default | `CODEX_MODEL`, else Codex's own config | default | `--model` |
| read-only (discuss, review) | write tools disabled | `-s read-only` | `DSH_PERMISSION_MODE=read-only` | `--mode plan` |
| writing code | `acceptEdits` | `-s workspace-write` | `workspace-write` | not supported |

During discussions CLIs run in an empty temp directory and see only the context pack, so they
do not pick up an unrelated `AGENTS.md`.

### Two traps worth knowing

1. **The Windows launchers of `dsh` / `agy` drop quotes.** Calling them directly corrupts
   embedded JSON examples, so `dsh` is resolved to `node .../lib/bin.js` to bypass the `.cmd` wrapper.
2. **Neither `dsh` nor `agy` reads stdin, and the command line is capped at 32K.**
   Both can read local files, so the full prompt is written to a temp file and only a short
   "read that file and answer as instructed" is passed on the command line.

> Under headless mode `agy` cannot show permission prompts; reading the temp file requires
> `--dangerously-skip-permissions`. It is combined with `--mode plan` (read-only) so agy can
> read but never write. If your environment disallows this, switch to api transport.

## Output artifacts

Each discussion writes to `sessions/<timestamp>_<requirement-slug>/`:

| File | Contents |
| --- | --- |
| `plan.md` | **the final plan** (Markdown): conclusion, decision log, change list, tests, risks, counterexample verdicts, reservations, discussion minutes |
| `plan.html` | the same content as a **single-file HTML**: inline styles, light/dark aware, opens offline, ready to forward for review |
| `transcript.jsonl` | every utterance (structured), replayable |
| `context.md` | the code context pack used for this run |
| `judgment.json` | raw verdict output |
| `meta.json` | requirement and repository info |
| `tasks.md` / `tasks.json` | task list from `split`; the former is for reading, the latter is what runs |
| `result.md` | execution result: verdict per task, open problems, merge and cleanup commands |
| `execute/` | diff, check output and raw review for every attempt |

## Requirement documents

`requirements/_template.md` is the requirement template (format only, no content). Usage:

```powershell
Copy-Item requirements\_template.md requirements\my-feature.md
```

Fill it in and pass it to `discuss` via `--file`. The section order mirrors what the
multi-model discussion cares about; the "already done, do not redo" and "already rejected,
do not raise again" sections in particular cut down repeated research and detours, so fill
them in carefully.

`requirements/*` is git-ignored by default (only the template is kept), so real requirement
documents are never accidentally committed.

## Using as an AI Agent Skill

The project is packaged as a standard Agent Skill (`SKILL.md` format) that both Claude Code
and dsh discover automatically; `agy` needs no skill of its own because it is called as a
model transport.

### Install / uninstall

```powershell
powershell -ExecutionPolicy Bypass -File skills\install.ps1              # install
powershell -ExecutionPolicy Bypass -File skills\install.ps1 -Uninstall   # uninstall
```

On macOS / Linux use `bash skills/install.sh` and `bash skills/install.sh --uninstall`.

The installer will:

1. create `.venv` if missing and install dependencies
2. write `skills/aidiscuss/runtime.conf` (project root and interpreter path)
3. run `setup` to probe models (skip with `-SkipSetup` / `--skip-setup`)
4. create junctions at `~/.agents/skills/aidiscuss` and `~/.claude/skills/aidiscuss`
   pointing back at this repository's skill source directory

Because they are junctions, any edit under `skills/aidiscuss/` takes effect immediately with
no reinstall.

### Invocation

Once installed, just tell your agent "use aidiscuss to discuss this change" in any project,
or call the wrapper directly:

```powershell
# health check (optional, 1-3 min)
powershell -NoProfile -ExecutionPolicy Bypass -File "$HOME\.agents\skills\aidiscuss\scripts\aidiscuss.ps1" doctor

# start a discussion in the background
powershell -NoProfile -ExecutionPolicy Bypass -File "$HOME\.agents\skills\aidiscuss\scripts\aidiscuss.ps1" start `
  --repo <target-repo> --file <requirement.md> --rounds 2 --out <output-dir>
```

Git Bash / WSL:

```bash
"$HOME/.agents/skills/aidiscuss/scripts/aidiscuss.sh" start \
  --repo /c/path/to/repo --file /c/path/to/req.md --rounds 2 --out /c/path/to/out
```

Wrapper subcommands:

| Subcommand | Description |
| --- | --- |
| `doctor` | really call every endpoint as a connectivity check |
| `models` | show the role -> model -> transport assignment |
| `config` | print the resolved project root, interpreter and config path (for debugging) |
| `discuss` | run a discussion in the foreground |
| `start` | run a discussion in the background and return immediately (requires `--out`) |
| `start run` | go from discussion to finished code in the background (requires `--out`); without auto-approval it ends once the tasks are split |
| `start execute` | run `execute` in the background (requires `--session`); logs go to the session directory |
| `start assets make` | generate assets in the background (requires `--session`); logs go to the session directory |
| `setup` / `split` / `approve` / `execute` | see "Commands" above |

### Why `start`

A full `--rounds 3` discussion takes about 40-60 minutes, far beyond a single command
timeout. `start` puts it in the background and returns immediately:

- logs: `<out>\run.out.log`, `<out>\run.err.log` (UTF-8)
- completion marker: `<out>\<time>_<summary>\plan.md` appears; check with `Test-Path "<out>\*\plan.md"`
- poll in separate calls; never block in a loop

### Troubleshooting

| Symptom | Fix |
| --- | --- |
| project root not found, or the project was moved | re-run the installer, or set `AIDISCUSS_HOME` |
| account restricted, needs verification or not logged in | fix it by running that CLI on its own, then run `setup` |
| checks fail before any change | the isolated directory lacks dependencies; use `--setup`, or `{repo}` to reach the original environment |
| `agy` not found | the project automatically tries `~/.gemini\bin\agy.exe`, usually nothing to do |
| one role keeps failing | change its `ROLE_*` alias in `.env` |
| discussion aborted | read `<out>\run.err.log` and report the raw error; do not retry blindly |

## Windows environment notes

- This machine has only **Windows PowerShell 5.1**, no `pwsh`; use `powershell` in commands.
  The wrappers still prefer `pwsh` when it exists.
- `.ps1` files must be saved as **UTF-8 with BOM**, otherwise PS 5.1 parses Chinese text as
  GBK and fails with a syntax error.
- The CLI entry point forces UTF-8 console output; when reading logs or files with
  PowerShell, prefer `-Encoding UTF8`.
- The Windows launchers of `dsh` / `agy` drop quotes; the project already routes around
  that (via `node lib/bin.js` and temp files).

## Repository layout

```
app/
  cli.py           CLI entry point
  config.py        .env loading + model/role registry
  schemas.py       all structured data (Pydantic)
  llm.py           unified call layer: CLI and API transports
  prompts.py       role system prompts
  context.py       directory tree / retrieval / snippet reading / citation validation
  orchestrator.py  discussion orchestration
  execute.py       split, approve, implement, review
  gitops.py        isolated worktree and change-scope checks
  progress.py      progress records for discussions and executions
  room.py          rooms: invite codes, encrypted connections, request relay
  node.py          host, join, share models, run requests for others
  remote.py        call other members' models from discussions and reviews
  patch.py         checks on other people's changes before they are written
  cluster.py       workspaces for cluster mode
  generators.py    image and audio generators
  assets.py        asset tasks
  settings.py      unattended settings
  gui.py           backend of the local GUI
  web/index.html   the GUI page
  setup_env.py     model probing, writes .env
  render.py        Markdown + HTML plan rendering
evals/
  smoke_test.py    discussion smoke test, no model calls
  execute_test.py  execution tests: real temporary git repos, fake models
  room_test.py     room tests: real local encrypted connections, fake models
  team_test.py     collaboration modes, assets and local models
skills/
  install.ps1      install/uninstall (Windows)
  install.sh       install/uninstall (macOS / Linux)
  aidiscuss/
    SKILL.md       Agent Skill entry
    reference.md   options, roles, artifacts, troubleshooting
    runtime.conf   project root and interpreter path (generated, git-ignored)
    scripts/       cross-platform wrappers (ps1 / cmd / sh)
requirements/
  _template.md     requirement template (real requirement docs are git-ignored)
AGENTS.md          project-level agent conventions (PowerShell 5.1, UTF-8 BOM, ...)
```

## Tests

```powershell
.\.venv\Scripts\python.exe evals\smoke_test.py
.\.venv\Scripts\python.exe evals\execute_test.py
.\.venv\Scripts\python.exe evals\room_test.py
.\.venv\Scripts\python.exe evals\team_test.py
```

Model calls are mocked; it verifies orchestration, citation validation, deduplication,
rendering and persistence end to end without spending any quota.

## Performance

Over CLI transports a single discussion call takes roughly 20-90 seconds (startup and exploration
overhead). Four roles run in parallel within a round, so a full `--rounds 3` discussion
takes about **40-60 minutes**.

## Known limitations

- `discuss` only produces plans; `execute` needs a git repository, and runs tasks in parallel only when
  room members take part
- Model review does not replace reading the diff yourself, especially where tests are missing
- `claude` and `agy` are wired up from their documentation; on 2026-12-28 account status on the
  development machine prevented verifying them end to end
- macOS / Linux have only passed automated tests, not runs with real models; see [Supported systems](#supported-systems)
- Rooms have only been tested with two separate processes on one computer, not across two machines or
  the internet; sharing `claude` is untested because of the account issue above
- ComfyUI has produced a real image with one SDXL-type model (6 GB VRAM, about 4 minutes including
  model loading); command-line generators and music models have only been tested with fake programs
- Several reviewers at once has only been tested with fake models
- Cluster mode does not preserve changes to executable permissions
- In one trial on a small feature, discuss + execute took 18 model calls versus 1 for a single
  agent. For small changes, a single agent is the better deal
- Context is truncated by a character budget, so very large repos may drop relevant files
  (tune `budget_chars` in `context.py`)
- Counterexamples are deduplicated across rounds by normalized text; **semantically identical
  but differently worded** counterexamples are not merged and each takes a row (the judge
  points out "same issue as CE-x" in its rationale but does not merge them)
- `temperature` cannot be controlled over CLI transports
- `agy`'s `gpt-oss-120b` occasionally returns 503 (server-side capacity)

## Fix log

### 1. Counterexample verdicts never matched

**Symptom**: `_counterexample_rows()` matched the judge's verdicts against
`ce.scenario.strip()` exactly, but the judge paraphrases the scenario, so the two strings
never matched - in a real run all 10 counterexamples **degraded to `unknown`**.

```
judgment.counterexample_verdicts[0].scenario
  = "render_html 抛出未捕获异常导致 run_discussion 中断、_persist 未执行"
skeptic.counterexamples[0].scenario
  = "render_html 渲染时抛异常，run_discussion 崩溃，已有产物丢失"
```

**Fix**: `prompts.index_counterexamples()` assigns each counterexample a stable id
(`CE-1`, `CE-2`, ...), `render_history()` renders that id into the transcript
(`- [CE-1] scenario: `), the judge returns verdicts by id, and `_counterexample_rows()`
became **id-first with a text fallback** (still works for old data without ids).

**Verification**: in a real discussion, alignment went from `0/10` to `8/8`, with a real
split (5 valid / 3 invalid).

The judge in that very discussion had produced this verdict:

> `scenario 转义后与 counterexample_verdicts 原始字典键失配导致 valid/invalid 全部退化为 unknown` - verdict: **valid**

It predicted the bug but, for the same reason, could not match it up.

### 2. Deduplication dropped later verdicts

**Symptom**: `_counterexample_rows` deduplicated on the `scenario` text. If the same
counterexample was only ruled on in round two while an earlier record with the same text had
already won, **the new record carrying the verdict was discarded as a duplicate**.

**Fix**: deduplicate by **normalized text** (collapsed whitespace + lowercase); within a
group, if a later record carries a verdict and the earlier one does not, replace it.

**Fixed along the way**: once any verdict carries an id, the **text fallback is disabled**,
otherwise the same scenario text could be attributed to a different id. The text fallback now
only serves historical data without ids.

### 3. Multi-line text collapsed by the browser

**Symptom**: free text emitted by `_html_proposals` / `_html_claims` / `_html_bullets`
had its newlines and indentation collapsed into a single line by the browser's default
`white-space` rules, destroying the layout of multi-line plans and code snippets.

This was found by counterexamples `CE-3` / `CE-7` from that discussion (judged `valid`).

**Fix**: added `.freetext { white-space: pre-wrap; }` and applied the class to all three
free-text containers.

### 4. The verdict style classes were dead code

CSS defined `.verdict-valid` / `.verdict-invalid`, but `_html_table()` ran every cell
through `_esc()` only, so the two class names were never referenced and verdicts could only
be rendered as plain text.

**Fix**: introduced a `_Raw` marker type so `_cell()` can inject already-escaped fragments
directly, and changed the verdict column to `<span class="verdict-valid">valid</span>`.

### 5. Inconsistent write-failure protection

Writing `plan.html` had a `try/except OSError`, but the `meta.json` write right after it did
not - on a full disk or permission error the exception escaped `_persist`, leaving a
half-written session directory.

**Fix**: all writes in `_persist` go through `_write_text()` and are isolated one by one.

### 6. `_title()` never appended its ellipsis

`cleaned[:limit] + ("" if len(cleaned) > limit else "")` produced an empty string in both
branches, so titles longer than 60 characters were silently truncated with no ellipsis.
An ellipsis had been eaten by a PowerShell here-string earlier; this is now fixed.