---
name: aidiscuss
description: Several AI models discuss a code change before anyone writes it. Roles (scout, architect, implementer, skeptic, tester, host, judge) read the real repository, take independent positions, challenge each other and produce a reviewable plan (plan.md and a single-file plan.html). Can also carry on to finished code, where one model writes it and another vendor's model reviews it, after the user approves the task list or has turned on auto-approval. Use when the user asks for an implementation plan, a multi-model discussion or review, a risk check before coding, or to take a change from requirement to finished code with several models. Works through the local claude, codex, dsh and agy CLIs, so no API key is needed.
whenToUse: The user wants a design, technical review or risk check for a code change, a plan tested against counterexamples before coding, or several models to discuss, write and review the change.
---

# AIDiscuss  多模型代码方案讨论器

把一次代码改动交给多个 AI 角色讨论，基于仓库里的**真实代码**产出可评审、可执行的方案。
角色：`scout` 选文件、`architect` 定结构、`implementer` 出改动清单、`skeptic` 只找反例、
`tester` 定测试标准、`host` 主持收敛、`judge` 裁决并出最终方案。

Skill 安装位置（`config` 子命令可以查看项目源目录）：

- `C:\Users\<你>\.agents\skills\aidiscuss`（dsh 与 Claude Code 共用）
- `C:\Users\<你>\.claude\skills\aidiscuss`（Claude Code）

## 何时用 / 何时不用

**适合**：用户说先出个方案多模型讨论一下让几个模型一起评审动手前帮我评估风险；
改动跨多个文件、涉及兼容性或数据迁移，值得先讨论再写代码。

**不适合**：明确的单点小修（直接改更快）；用户只想让当前 agent 直接实现。

## 使用流程

### 1. 体检（每个会话第一次调用时做一次）

Windows PowerShell（本机没有 pwsh，用 `powershell`）：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "$HOME\.agents\skills\aidiscuss\scripts\aidiscuss.ps1" doctor
```

Git Bash / WSL：

```bash
"$HOME/.agents/skills/aidiscuss/scripts/aidiscuss.sh" doctor
```

`doctor` 会真实调用每个端点，约 1~3 分钟。只想知道角色分配用 `models`（秒级）。

### 2. 启动讨论

**关键：完整讨论很慢**`--rounds 3` 实测约 40~60 分钟，远超单条命令的超时。
所以默认用 `start` 子命令**后台启动**，然后轮询产物。

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "$HOME\.agents\skills\aidiscuss\scripts\aidiscuss.ps1" start `
  --repo "C:\绝对路径\目标仓库" `
  --file "C:\绝对路径\需求.md" `
  --rounds 2 `
  --out "C:\绝对路径\输出目录"
```

| 参数 | 说明 |
| --- | --- |
| `--repo` | **被讨论的代码仓库**（不是 AIDiscuss 自己） |
| `--file` / `--requirement` | 需求描述：文件路径，或直接给文字 |
| `--rounds` | 讨论轮次，默认 3；小改动用 1~2 |
| `--out` | 输出目录；**`start` 必填**，产物落在这里 |
| `--no-scout` | 跳过 LLM 选文件阶段，只用关键词检索 |

Git Bash / WSL 下换成 `sh` 版脚本即可（`start` 会自动转交给 PowerShell 实现）：

```bash
"$HOME/.agents/skills/aidiscuss/scripts/aidiscuss.sh" start \
  --repo "/c/path/to/repo" \
  --file "/c/path/to/req.md" \
  --rounds 2 \
  --out "/c/path/to/out"
```

`start` 立即返回 PID 与输出目录，日志写到 `<out>\run.out.log` 和 `<out>\run.err.log`。

前台直接跑（仅适合 `--rounds 1`、并确认不会超时）：

```
... aidiscuss.ps1 discuss --repo <仓库> --file <需求.md> --rounds 1 --out <目录>
```

**换人**：用户说“让 codex 写代码”“让 deepseek 挑错”这类话时，加 `--role 角色=模型`，每个角色写一次，只影响这一次运行。
先用 `models` 看现在的分配和模型别名，本机和其他电脑上的模型都能用。

| 命令 | 能换的角色 |
| --- | --- |
| `discuss` / `start` | `scout`、`architect`、`implementer`、`skeptic`、`tester`、`host`、`judge` |
| `split` | `splitter`（拆任务），只能用本机模型 |
| `execute` / `start execute` | `coder`（写代码）、`reviewer`（验收） |
| `run` / `start run` | 以上全部 |

- `coder` 和 `reviewer` 要用不同厂家的模型，否则不会执行。换其中一个时看看要不要一起换，例如
  `--role coder=codex --role reviewer=deepseek`。只有用户明确同意，才加 `--allow-same-family`。
- 只有 `skeptic` 和 `reviewer` 能填几个模型，用逗号分开，例如 `--role skeptic=codex,deepseek`。
- 用户要求长期换时，改项目根 `.env` 里的 `ROLE_*`；重跑 `setup` 会重新分配。

### 3. 等待与汇报

启动后先向用户报告：输出目录、预计耗时、可以先去忙别的。
然后**分次轮询**，每次调用只查一次状态，不要用死循环阻塞：

```powershell
Test-Path "<out>\*\plan.md"                    # True 即完成
Get-Content "<out>\run.err.log" -Encoding UTF8 -Tail 20   # 看是否有报错
Get-Content "<out>\run.out.log" -Encoding UTF8 -Tail 20   # 看进度
```

（日志是 UTF-8；Git Bash 下直接 `tail` 即可。）

产物在 `<out>` 下自动新建的 `<时间>_<需求摘要>` 子目录里，这个子目录就是后面说的**会话目录**；日志留在 `<out>`。
每次讨论换一个新的 `<out>`，免得把上次的方案当成这次的。

完成后读取会话目录里的 `plan.md`，用中文向用户汇报：

1. 一句话结论
2. 决策记录与关键取舍
3. 改动清单（`文件:符号`）
4. 反例判定：哪些反例被判 `valid`、方案如何应对
5. 未解决分歧与风险
6. 产物路径：`plan.md`、`plan.html`（HTML 可直接打开或转发评审）

### 4. 落地（仅当用户要求）

**用户说“直接做完”“只等结果”时**，用本节末尾的 `start run`，不要自己动手写代码来代替执行阶段：
那样会跳过独立分支、检查命令和另一家模型的验收。

1. 开始前运行 `unattended`（不带参数，只查看）看 `approve` 是不是开着，并问清检查命令。
2. **开着**：直接 `start run`，会一直做到写完代码。
3. **关着**：先告诉用户，拆完任务后要他本人确认一次；不想确认的话，由他自己在终端里运行 `unattended approve on`。
   他没有回应也照样 `start run`，停下后把清单要点和 `approve` 命令交给他，等他确认。
   你不能替他打开这个设置。

分步做：

1. **拆任务**：先问清用户用什么命令检查代码，不要自己编。隔离目录里没有未提交的文件，
   依赖用 `--setup` 准备，或在命令里用 `{repo}` 指向原仓库。

   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File "$HOME\.agents\skills\aidiscuss\scripts\aidiscuss.ps1" split `
     --session "<会话目录>" --check "npm test" --setup "npm ci"
   ```

2. **确认**：把 `tasks.md` 的要点讲给用户，然后请**用户自己**在终端里运行 `approve`，或在界面里点确认。
   用户已经打开自动确认时，你可以直接运行 `approve --session "<会话目录>"`；没打开时它会拒绝你。
   你不能代替用户确认，也不能通过写 `approval.json`、模拟终端等方式绕过。
3. **执行**：用户确认后，后台运行并像讨论一样分次查看，`<会话目录>\result.md` 出现即结束。

   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File "$HOME\.agents\skills\aidiscuss\scripts\aidiscuss.ps1" start execute `
     --session "<会话目录>"
   ```

4. **汇报** `result.md`：哪些通过、哪些需要人处理、参考意见、合并命令。不要替用户合并或推送。

中断后重新运行同一条命令即可续跑。

用户想从需求一直做到完成时，用 `start run`，参数是 `discuss` 和 `split` 的合并，`--out` 必填：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "$HOME\.agents\skills\aidiscuss\scripts\aidiscuss.ps1" start run `
  --repo "<仓库>" --file "<需求.md>" --check "npm test" --setup "npm ci" --out "<输出目录>"
```

用户没有打开自动确认时，它拆完任务就会结束，这时会话目录里有 `tasks.md`；接着按上面第 2 步请用户确认，再 `start execute`。

### 5. 图形界面和联机

用户想看进度，或想让自己的几台电脑协作时，请他运行 `gui` 子命令，会打开一个本机网页。
其他电脑的模型写成 `名字/模型`，例如 `--role skeptic=笔记本/codex`；用之前要先在界面里进房间。

- 这样会把需求和相关代码发到那台电脑，先跟用户说清楚并得到同意。
- 确认"房间里全是我自己的电脑"、开启共享、登记工位、同意其他电脑的请求、打开无人值守设置、发邀请码都由用户自己决定，你不能代劳。
- 分工协作：`split` 或 `run` 加 `--team auto`，集群再加 `--remote <远端名>`。清单里会写明由谁做，讲给用户听。

### 6. 制作图片和音频

用 `assets plan` → 用户确认 → `assets make`，再请用户在界面里挑选。`make` 每张约 1 分钟，数量多时用
`start assets make --session <会话目录>` 后台运行，看会话目录里 `run.out.log` 的最后一行判断结果。
`assets approve` 和 `approve` 的规则一样：没打开自动确认时，只能由用户自己运行。能做哪些种类用 `assets generators` 查看。

## 失败处理

- **某端点 FAIL**：`agy` 不在 PATH 时项目会自动去 `~/.gemini\bin` 找，通常无需处理。
- **某角色一直失败**：先运行 `setup` 按本机可用的模型重新分配；也可以编辑项目根的 `.env` 换别名，例如
  `ROLE_SKEPTIC=claude`（与提案方仍是不同模型族）、`ROLE_ARCHITECT=sonnet`。
- **讨论中途报错**：读 `<out>\run.err.log`，把错误原文交给用户，**不要自行反复重试**。
- `discuss` **只出方案、不改代码**。用户要落地时，走上面第 4 步。

详细参数、角色/模型表、输出文件、已知限制见 [reference.md](reference.md)。