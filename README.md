# AIDiscuss

[English](README.en.md) | 中文

多模型代码方案讨论器。针对项目里的一个功能改动，组织多个 AI 角色基于**真实代码**讨论，产出一份可评审、可执行的落地方案；你确认后，还可以由一个模型写代码、另一个厂家的模型验收。

支持两种调用方式，可按模型混用：

- **`cli`（默认）**  直接调用本机已登录的 CLI，**不消耗 API Key**
- **`api`**  调用云端 API（需要 Key）

## 模型端点

| 别名 | 通道 | 说明 |
| --- | --- | --- |
| `claude` | Claude Code CLI | `claude -p` |
| `codex` | Codex CLI | `codex exec`；没单独装命令行时，自动使用 Codex 桌面版自带的 |
| `deepseek` | dsh | `@deepseek-ai/dsh` |
| `gemini` | **agy** | Antigravity，默认 `gemini-3.8-flash-high` |
| `sonnet` | **agy** | `claude-sonnet-4-6` |
| `opus` | **agy** | `claude-opus-4-6-thinking` |
| `gpt` | **agy** | `gpt-oss-120b-medium` |
| `local` | 本机的 Ollama 等 | 见[本地模型](#本地模型) |

> `agy` 是 Antigravity CLI，一个 harness 里同时提供 Gemini / Claude / GPT 多个模型，
> 用 `--model` 切换。不需要单独安装各家 CLI。

不需要全部装齐，**有一个能用就能跑**；有两家以上，互相挑错才有意义。

## 角色分工

| 角色 | 默认模型 | 职责 |
| --- | --- | --- |
| scout | deepseek | 从文件列表挑相关文件 |
| architect | claude | 目标结构、接口/数据变更 |
| implementer | deepseek | 逐文件改动清单、兼容性 |
| skeptic | **gemini** | **只找反例**，不给方案、不下结论；可以填几个模型 |
| tester | deepseek | 测试用例与通过标准 |
| host | deepseek | 判断收敛、提炼未解决分歧 |
| judge | claude | 分歧裁决、反例判定、最终方案 |
| splitter | claude | 把方案拆成任务（`split`） |
| coder | deepseek | 写代码（`execute`），只能是 dsh、codex 或 claude 命令行 |
| reviewer | claude | 验收代码（`execute`），必须和 coder 不同厂家；可以填几个模型 |

设计要点：**提案方（claude/deepseek）与审查方（gemini）来自不同模型族**，避免自我认同；Gemini 只做窄任务，不做裁决。

上表是没运行过 `setup` 时的默认值。`setup` 会按你电脑上实际能用的模型重新分配，写进 `.env`：有两家以上时，两家各提方案、**互相挑错**；验收用写代码以外的模型，最多两家。

**谁做什么都可以换**，只要是这台电脑能用的模型。临时换：界面里点开**谁来做什么**，或加 `--role`。长期换：改 `.env`：

```
ROLE_ARCHITECT=sonnet     # 改用 agy 的 Claude
ROLE_JUDGE=opus           # 让裁决更强
ROLE_SKEPTIC=codex,deepseek   # 两家同时挑错，反例合成一份，注明是谁提的
ROLE_REVIEWER=codex,claude    # 两家同时验收，谁提出的硬伤都要改
```

## 快速开始

需要：Python 3.11 以上、git，以及 `claude`、`codex`、`dsh`、`agy` 中至少一个已经登录。放在哪个目录都可以。

```powershell
# Windows，在本仓库目录里
powershell -ExecutionPolicy Bypass -File skills\install.ps1
```

```bash
# macOS / Linux
bash skills/install.sh
```

安装脚本会建好 `.venv`、装依赖、注册 skill，再实测哪些模型能用并分配角色。换电脑、换目录、换账号后，重跑一次就行。

之后在任意目录里：

```powershell
$aid = "$HOME\.agents\skills\aidiscuss\scripts\aidiscuss.cmd"

& $aid discuss --repo . --file 需求.md        # 1. 讨论，最后会打印会话目录
& $aid split   --session <会话目录> --check "npm test" --setup "npm ci"   # 2. 拆任务
& $aid approve --session <会话目录>           # 3. 你看过后输入 yes
& $aid execute --session <会话目录>           # 4. 写代码、检查、验收
```

只想要方案的话，做到第 1 步就行。

### 换电脑、换账号

| 情况 | 处理 |
| --- | --- |
| 换了账号，或某个模型突然不能用 | `setup`：逐个真实调用，按结果重新分配角色；`--dry-run` 只看不改 |
| 程序装在特殊位置 | 在 `.env` 里写完整路径：`CLAUDE_PATH`、`CODEX_PATH`、`DSH_PATH`、`AGY_PATH` |
| 没有命令行，只有 API Key | 在 `.env` 里填 Key 再跑 `setup`。能讨论和验收，不能写代码 |
| 只有一家模型 | 可以讨论；执行时加 `--allow-same-family`，验收的可靠性会打折扣 |

账号和密钥只存在各 CLI 自己的登录状态和本机 `.env` 里，`.env` 不会进 git。把仓库发给别人时不要带上 `.env` 和 `sessions/`。

macOS / Linux 先设一个简称，后面的命令把 `& $aid` 换成 `aid`：

```bash
alias aid="$HOME/.agents/skills/aidiscuss/scripts/aidiscuss.sh"
aid discuss --repo . --file 需求.md
```

## 支持的系统

目标是 Windows、macOS、Linux 都完整支持。代码是同一份，每次推送都会在三个系统上用安装脚本装一遍，再跑四套测试（Python 3.11 和 3.15）。这些测试用假模型，所以真实模型的效果要另外验证：

| | Windows | macOS | Linux |
| --- | --- | --- | --- |
| 安装脚本、自动测试 | ✅ 通过 | ✅ 通过 | ✅ 通过 |
| 用真实模型讨论、写代码、验收 | ✅ 跑通 | 待实测 | 待实测 |
| 多台电脑协作 | ✅ 一台电脑上模拟两台，真实模型 | 只用假模型测过 | 只用假模型测过 |
| Codex 自带生图、ComfyUI | ✅ 实测 | 待实测 | 待实测 |

后续计划：

1. 在 macOS、Linux 真机上登录 `codex`、`claude`、`dsh`，各跑一次完整的讨论和执行。
2. 在 macOS、Linux 上确认讨论时只读、共享时读不到本机文件。各家命令行在不同系统上的沙箱不一样，不能照搬 Windows 的结论。
3. 用两台真实电脑联机，包括不同系统之间互连。
4. 没有桌面的 Linux 服务器：图形界面要能方便地从另一台电脑打开。现在只能用 SSH 转发端口。
5. 在 macOS、Linux 上接 ComfyUI 和本地音乐模型。

## 图形界面

```powershell
& $aid gui
```

会在浏览器里打开一个只有本机能访问的页面，可以发起任务、看进度、确认清单、看别人写的改动、挑素材，以及联机。命令行里跑的任务也会显示在里面。

## 多台电脑协作

主要用来让**你自己的几台电脑**配合干活，也可以和信任的项目伙伴联机。你发出的需求和代码，对方和房主都能看到。

1. 一台电脑点**自己开房间**，在其他电脑上粘贴邀请码，点**加入**。
2. 在**共享我的模型**里勾选要共享的。默认什么都不共享。
3. 房间里能看到谁在线、每台共享了什么、哪些正忙，以及各自的任务进度。

### 账号只能本人用

Claude、ChatGPT（Codex）、DeepSeek 等服务的条款都不许把个人账号给别人用，让朋友的请求跑在你的账号上也算。所以：

| 房间里是 | 能共享什么 |
| --- | --- |
| 全是你自己的电脑 | 都可以。先勾选**房间里全是我自己的电脑**，换房间后要重新确认 |
| 有别人 | 本地模型；你自己的 API，是否允许以及能不能给别人用，看服务商的条款 |
| 有别人，又想用各自的账号 | 用下面的集群：每人登录自己的账号，在自己的电脑上干活，每个任务都要本人点同意 |

自己用也要注意：别用多个账号绕过用量限制，别让几台电脑长时间满负荷挂机，也要确认所在地区在服务商的支持范围内。条款会变，以各家官网为准；这里是我们的理解，不是法律意见。

**怎么连**：只有房主需要能被连到，默认 TCP 端口 8765，几个人都一样。

| 情况 | 做法 |
| --- | --- |
| 同一个局域网 | 直接用邀请码；第一次开房时，Windows 防火墙可能会问，要允许 |
| 不在同一个局域网 | 房主在路由器上转发这个 TCP 端口，并在开房前填公网 IP；或者双方都用 Tailscale 一类的虚拟局域网 |

### 三种协作方式

| | 初级：参与讨论 | 中级：帮忙改代码 | 高级：集群 |
| --- | --- | --- | --- |
| 对方做什么 | 提方案、挑错、验收 | 改好文件传回来 | 在自己电脑上写代码、跑测试、推送分支 |
| 对方要准备什么 | 共享一个模型 | 共享一个模型 | 登记**工位**：本机仓库、写代码的模型、检查命令、共用的 git 远端 |
| 对方能碰到什么 | 只看到发去的文字 | 只看到任务涉及的文件 | 整个仓库 |
| 怎么用 | **谁来参加**里选，或 `--role skeptic=李四/codex` | `--team auto` 或 `--team 李四/codex` | 同左，再加 `--remote origin` |

中级和高级由讨论会分工：拆任务时把在线成员的能力一起交给模型，由它给每个任务填上由谁做，写在清单里等你确认。没有依赖、改的文件不重叠的任务会同时进行。

不管谁写的，改动都会回到发起者的隔离目录，走同一套流程：范围检查 → 给你看改动 → 检查命令 → 另一家模型验收 → 提交到独立分支。不合并到你的分支。

- **别人写的代码运行前要你看过**，因为检查命令会在你的电脑上执行它。
- **登记工位相当于让对方在你的电脑上运行代码**：任务内容会交给你的模型去改仓库，再跑你登记的检查命令。只对完全信任的伙伴开放。
- **没确认是自己的电脑时，用账号写代码的工位不会自动接单**，每个任务都要点同意。
- 集群会往共用远端推送 `aidiscuss/` 开头的分支，能读这个远端的人都看得到，也可能触发那边的自动构建。
- 联机成员不能改 `.git*`、钩子目录和自动构建配置。

### 共享出去的是什么

- 文字模型：没有读写文件、运行命令和上网的能力。每次打开共享时会用一个带暗号的文件实测，能读到就拒绝共享。`agy` 关不掉这些能力，所以不能共享。
- 生成器：对方只能给描述、尺寸和时长，命令和工作流由你定。
- 每次房间默认最多帮别人跑 20 次。工位返工不另外计数。
- Codex 和 Claude 会带上你的全局说明文件（如 `~/.codex/AGENTS.md`），对方能让模型复述它，这一项关不掉。有这个文件时，共享前会提醒你。
- 请求方取消或掉线，正在跑的模型会停掉。

发送前会拦下常见格式的密钥，但不能代替你自己检查。连接用 TLS 加密，证书指纹写在邀请码里。

## 无人值守

每一步都可以单独设成不问你，**默认全部关闭**。在界面的**无人值守**里勾选，或在终端里用 `unattended <设置名> on`。

| 设置 | 打开后 |
| --- | --- |
| `approve` | 自动确认任务清单和素材清单 |
| `remote_code` | 自动运行别人写的代码 |
| `fallback_local` | 对方失联或失败时，改由你的模型完成 |
| `export_assets` | 素材自动选第一张合格的，并复制进项目（不覆盖已有文件） |
| `accept_ask` / `accept_code` / `accept_asset` / `accept_task` | 自动同意别人的提问 / 改代码 / 生成素材 / 派到工位的任务 |
| `rejoin` | 断线或重开后自动回到房间、恢复共享，邀请码不变 |

四个 `accept_` 只在当前房间有效，主动离开或换房间会自动关掉。用账号的模型和工位，要先确认房间里全是自己的电脑，自动同意才生效。界面要一直开着，电脑不能睡眠。次数跑满会停止出借，长时间挂着要先调高。

从需求一直做到完成：

```powershell
& $aid run --repo . --file 需求.md --check "npm test" --setup "npm ci" --team auto --remote origin
```

没打开 `approve` 时，拆完任务会停下等你确认。

## 本地模型

**文字模型**：在 `.env` 里填 `LOCAL_MODEL=qwen3:8b`（可以用逗号写多个，别名是 `local`、`local2`…），默认连本机的 Ollama；LM Studio 等填 `LOCAL_BASE_URL=http://127.0.0.1:1234/v1`。`setup` 会自动发现正在运行的 Ollama。

- 能参加讨论、验收，也能写代码（输出改好的文件），也能共享给房间里的其他电脑。
- 小模型的水平差别很大，所以不会自动分配角色，要自己在 `ROLE_*` 里指定。
- 材料超过 `LOCAL_CONTEXT`（默认 16384）会直接报错，不会悄悄截断。

**图片和音频**：把 `generators.example.json` 复制成 `generators.json` 再改。支持 ComfyUI，以及任何能用命令行调用的本地模型。

- ComfyUI：先启动它。SDXL 类模型可以直接用自带的 `workflows/sdxl.json`，把 `ckpt_name` 改成你的模型文件名。其他模型从 ComfyUI 界面导出 API 格式的工作流，把要替换的值改成 `{prompt}`、`{width}`、`{height}`、`{seed}`、`{seconds}`。
- `native` 是模型擅长的边长，SDXL 填 1024：先按这个大小画，再缩放到要求的尺寸。SDXL 不懂中文，素材描述要写英文。
- 命令行：用 `{prompt_file}` 读描述，把结果写到 `{out}`。

## 制作素材

Codex 能用时自带生图，不用另外配置。

```powershell
& $aid assets plan    --repo . -r "背包界面的 8 个图标，水墨风格"   # 或 --session <讨论会话>
& $aid assets approve --session <会话目录>
& $aid assets make    --session <会话目录>     # --use 李四/sdxl 指定生成器；--only 编号 --note "亮一点" 重做一条
& $aid assets export  --session <会话目录>     # 先在界面里挑选，或用 assets pick
```

程序会检查尺寸、透明背景、空白图、音频时长和爆音，不合格自动重做，最多 3 次。好不好看、好不好听由你决定。生成的内容能不能商用，要看所用模型的许可。

## 命令

| 命令 | 说明 |
| --- | --- |
| `setup` | 实测这台电脑能用的模型，分配角色并写入 `.env` |
| `discuss` | 执行讨论，产出方案 |
| `split` | 把方案拆成任务清单 `tasks.md` |
| `approve` | 由人在终端里确认任务清单；打开了无人值守的 `approve` 时直接通过 |
| `execute` | 按清单写代码、检查、验收；中断后再运行会接着做 |
| `run` | 从讨论一直做到写完代码 |
| `assets` | 制作图片和音频：`plan`、`approve`、`make`、`pick`、`export`、`generators` |
| `unattended` | 查看或修改无人值守设置 |
| `gui` | 打开图形界面，联机也在这里 |
| `doctor` | 检查实际用到的端点是否可用 |
| `models` | 查看角色 → 模型 → 传输的分配 |

`discuss` 参数：

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `--repo` | `.` | 待讨论的代码仓库 |
| `--requirement` / `--file` |  | 需求描述 |
| `--rounds` | 3 | 最大讨论轮次（1~6） |
| `--out` | `sessions/` | 输出目录 |
| `--no-scout` | 关 | 跳过 LLM 选文件，只用关键词检索 |
| `--resume` |  | 从已有会话目录续跑（读它的 `state.json`） |
| `--context-budget` | `AIDISCUSS_CONTEXT_BUDGET` / 60000 | 材料包字符预算 |
| `--history-budget` | `AIDISCUSS_HISTORY_BUDGET` / 40000 | 交叉质询历史字符预算，0=不限制 |
| `--with-minutes` | 关 | 把完整讨论纪要也写进方案（默认不写，纪要留在 `transcript.jsonl`） |
| `--plan-scope` | `latest` | 方案第 2~4 节的发言范围：`latest`=每个角色只取最终立场，`all`=所有轮次 |
| `--role` |  | 这一次换用别的模型，如 `skeptic=李四/codex`，可重复；`execute` 也支持 |

## 工作流程

```
选文件(scout) → 材料包
      
第1轮：各角色独立出立场（互相不可见，防从众）
      
第2+轮：交叉质询 → 主持人判断收敛
      
裁决(judge) → 渲染 Markdown 方案 → 落盘
```

### 执行阶段

```
split 拆任务 → approve 人确认 → 每个任务：写代码 → 程序检查 → 另一家模型验收 → 提交到独立分支
                                              └── 不通过就返工，最多 2 次，之后停下交给你
```

- **不动你的工作区**：代码写在仓库旁边的 `.aidiscuss-wt/` 里，分支是 `aidiscuss/<会话时间>`，不合并；只有用 `--remote` 开集群时才推送。合并和清理的命令写在 `result.md` 里。位置可用 `AIDISCUSS_WORKTREE_ROOT` 改，不要放进系统临时目录。
- **检查命令由你给**：`--check` 可以写多个，每个任务完成后都要全部通过。它们会在你的电脑上直接执行，模型不能增加或修改。改动之前会先跑一遍，本来就不通过的话不会开始。
- **隔离目录里没有未提交的文件**：依赖用 `--setup "npm ci"` 这类命令准备；也可以在命令里用 `{repo}` 指向原仓库，例如 `--check "{repo}\.venv\Scripts\python.exe -m pytest"`。
- **程序负责的部分**：改动是否超出清单里的文件、检查是否通过、模型有没有自己提交，都由程序判断，不听模型汇报。
- **中断或停下后**：重新运行同一条 `execute`，会先检查和验收已有的改动，没通过再让模型接着改。你也可以先自己在隔离目录里改好再重跑，不用提交。
- **确认由人做**：在终端里输入，或在界面里点；也可以预先打开无人值守的 `approve`。确认后又改了清单，需要重新确认。
- 单条命令默认最多 900 秒，用 `AIDISCUSS_CHECK_TIMEOUT` 调整。

**每轮结束都会落盘 `state.json` + `transcript.jsonl`**：中途任何一次调用失败
（限流、超时、JSON 解析失败）都不会丢掉已经跑完的轮次。修复后直接
`--resume <那次会话目录>` 续跑即可，已完成的轮次不会重跑。

```powershell
.\.venv\Scripts\python.exe -m app.cli discuss `
  --repo D:\path\to\project --file requirement.md
# 中途挂了  用日志里打印的会话目录续跑
.\.venv\Scripts\python.exe -m app.cli discuss --resume sessions\20260921-133835_xxx
```

### 成本控制

一次 `--rounds 3` 的讨论约 16~17 次模型调用，而**材料包会被塞进每一次调用**
它是最大的成本来源。实测一次典型讨论输入合计约 90 万~130 万字符。

| 手段 | 效果 |
| --- | --- |
| `--rounds 2`（甚至 1） | 角色调用成本 43% / 75% |
| `--context-budget 30000` | 约 32% |
| `--history-budget 20000` | 后期轮次的历史占用减半 |
| 拆小需求，一次只讨论一个改动点 | 材料包更小，结论更聚焦 |
| 默认不写讨论纪要（`--with-minutes` 才写） | 方案体积 51% |
| `--plan-scope latest`（默认） | 方案体积再 46% |
| `--no-scout` + proposer 侧用便宜模型 | 省一次调用，单价更低 |

每次讨论结束会打印实际开销：

```
成本：17 次调用，输入合计 1,301,204 字符（system 10,214 + user 1,290,990）
```

## 防幻觉设计

- 每条结论必须带 `文件:行号` 依据，**系统会校验文件与行号是否真实存在**
- 编造的引用会被剔除，对应结论标记 `未验证`
- 反例必须先被 judge 标为 `valid` 才进入最终方案
- 角色可申请补充文件（`request_context`），系统只满足一次，避免上下文无限膨胀

## 各 CLI 的适配差异

| | claude | codex | dsh | agy |
| --- | --- | --- | --- | --- |
| prompt 传递 | stdin | stdin | 临时文件 | 临时文件 + `-p` |
| system prompt | `--append-system-prompt` | 拼进正文 | 拼进正文 | 拼进正文 |
| 输出正文位置 | JSON 的 `result` | `-o` 指定的文件 | stdout | JSON 的 `response` |
| 选模型 | 默认 | `CODEX_MODEL`，不填用 Codex 自己的配置 | 默认 | `--model` |
| 讨论、验收时只读 | 禁用写工具 | `-s read-only` | `DSH_PERMISSION_MODE=read-only` | `--mode plan` |
| 写代码 | `acceptEdits` | `-s workspace-write` | `workspace-write` | 不支持 |

讨论时 CLI 在空的临时目录里运行，只看材料包，不会顺着目录加载无关的 `AGENTS.md`。

### 两个必须踩过的坑

1. **`dsh` / `agy` 的 Windows 启动器会丢引号。** 直接调用会破坏 JSON 示例，
   因此 `dsh` 会自动定位到 `node .../lib/bin.js` 绕过 `.cmd` 包装。
2. **`dsh` / `agy` 都不读 stdin，且命令行有 32K 上限。**
   两者都能读本地文件，所以把完整 prompt 写进临时文件，只传一句「读取该文件并按要求作答」。

> `agy` 在 headless 下无法弹权限确认，读取临时文件需要
> `--dangerously-skip-permissions`；该参数与 `--mode plan`（只读模式）搭配使用，
> 保证它只能读、不能改。若你的环境不允许，可改用 api 传输。

## 输出产物

每次讨论写入 `sessions/<时间>_<需求摘要>/`：

| 文件 | 内容 |
| --- | --- |
| `plan.md` | **最终方案**（Markdown）：结论、决策记录、改动清单、测试、风险、反例判定、保留意见（纪要默认不写入，见 `transcript.jsonl`） |
| `plan.html` | 同上内容的**单文件 HTML**：内联样式、明暗主题自适应、可离线打开、可直接转发评审 |
| `transcript.jsonl` | 全部发言（结构化），可回放 |
| `context.md` | 本次使用的代码材料包 |
| `judgment.json` | 裁决原始结果 |
| `meta.json` | 需求与仓库信息 |
| `tasks.md` / `tasks.json` | 任务清单（`split`）；前者给人看，后者是实际执行的内容 |
| `result.md` | 执行结果：每个任务的结论、没解决的问题、合并和清理命令 |
| `execute/` | 每次实现的 diff、检查输出、验收原文 |

## 需求文档

`requirements/_template.md` 是需求文档模板（只含格式，无具体内容）。用法：

```powershell
Copy-Item requirements\_template.md requirements\my-feature.md
```

填好后作为 `--file` 传给 `discuss`。模板的小节顺序对应多模型讨论的关注点，
其中「已经完成、不要重做的」和「已被否决、不要再提的路线」两节能显著减少
重复调研和绕路，建议认真填写。

`requirements/*` 默认被 git 忽略（只保留模板），因此真实需求文档不会被误提交。

## 作为 AI Agent Skill 使用

项目封装成了标准 Agent Skill（`SKILL.md` 格式），Claude Code 与 dsh 都能自动发现；
`agy` 无需单独安装 skill，它作为模型通道被 AIDiscuss 调用。

### 安装 / 卸载

```powershell
powershell -ExecutionPolicy Bypass -File skills\install.ps1              # 安装
powershell -ExecutionPolicy Bypass -File skills\install.ps1 -Uninstall  # 卸载
```

macOS / Linux 用 `bash skills/install.sh` 和 `bash skills/install.sh --uninstall`。

安装脚本会：

1. 没有 `.venv` 就创建，并安装依赖
2. 写入 `skills/aidiscuss/runtime.conf`（记录项目根与解释器路径）
3. 运行 `setup` 检测模型（`-SkipSetup` / `--skip-setup` 跳过）
4. 在 `~/.agents/skills/aidiscuss` 与 `~/.claude/skills/aidiscuss` 建立 Junction，指向本仓库的 skill 源目录

因为是 Junction，改 `skills/aidiscuss/` 下的任何文件立即生效，无需重新安装。

### 调用

装好后在任意项目里对 agent 说「用 aidiscuss 讨论这个改动」即可，也可以直接跑：

```powershell
# 体检（可选，1~3 分钟）
powershell -NoProfile -ExecutionPolicy Bypass -File "$HOME\.agents\skills\aidiscuss\scripts\aidiscuss.ps1" doctor

# 后台启动讨论
powershell -NoProfile -ExecutionPolicy Bypass -File "$HOME\.agents\skills\aidiscuss\scripts\aidiscuss.ps1" start `
  --repo <目标仓库> --file <需求.md> --rounds 2 --out <输出目录>
```

Git Bash / WSL：

```bash
"$HOME/.agents/skills/aidiscuss/scripts/aidiscuss.sh" start \
  --repo /c/path/to/repo --file /c/path/to/req.md --rounds 2 --out /c/path/to/out
```

包装脚本的子命令：

| 子命令 | 说明 |
| --- | --- |
| `doctor` | 真实调用每个端点做连通性体检 |
| `models` | 查看角色 -> 模型 -> 传输的分配 |
| `config` | 打印解析到的项目根、解释器、配置文件路径（排障用） |
| `discuss` | 前台执行讨论 |
| `start` | 后台执行讨论并立即返回（必须给 `--out`） |
| `start run` | 后台从讨论做到写完代码（必须给 `--out`）；没打开自动确认时，拆完任务就结束 |
| `start execute` | 后台执行 `execute`（必须给 `--session`），日志写在会话目录里 |
| `start assets make` | 后台生成素材（必须给 `--session`），日志写在会话目录里 |
| `setup` / `split` / `approve` / `execute` | 同上面「命令」一节 |

### 为什么用 `start`

完整讨论 `--rounds 3` 约 40~60 分钟，远超单条命令的超时。`start` 把讨论放到后台并立即返回：

- 日志：`<out>\run.out.log`、`<out>\run.err.log`（UTF-8）
- 完成标志：`<out>\<时间>_<需求摘要>\plan.md` 出现，可以用 `Test-Path "<out>\*\plan.md"` 检查
- 轮询时分次检查即可，不要用死循环阻塞

### 排障

| 现象 | 处理 |
| --- | --- |
| 找不到项目根，或项目搬过位置 | 重跑安装脚本；也可以设置环境变量 `AIDISCUSS_HOME` |
| 提示账号受限、需要验证或没登录 | 先单独运行那个 CLI 处理好账号，再运行 `setup` |
| 「检查命令（改动前）失败」 | 隔离目录里缺依赖，用 `--setup` 准备，或用 `{repo}` 指向原仓库里的环境 |
| `agy` 找不到 | 项目会自动尝试 `~/.gemini\bin\agy.exe`，一般无需处理 |
| 某角色持续失败 | 改 `.env` 里的 `ROLE_*` 换别名 |
| 讨论中断 | 读 `<out>\run.err.log`，把错误原文反馈出来，不要反复重试 |

## Windows 环境注意事项

- 本机只有 **Windows PowerShell 5.1**，没有 `pwsh`；命令一律用 `powershell`，
  包装脚本内部在有 `pwsh` 时会优先使用它。
- `.ps1` 文件必须保存为 **UTF-8 with BOM**，否则 PS 5.1 会按 GBK 解析中文，直接语法报错。
- CLI 入口已强制 UTF-8 控制台输出；用 PowerShell 读日志或文件时建议加 `-Encoding UTF8`。
- `dsh` / `agy` 的 Windows 启动器会丢引号，项目内部已绕过（走 `node lib/bin.js` 与临时文件）。

## 目录结构

```
app/
  cli.py           命令行入口
  config.py        .env 加载 + 模型/角色注册表
  schemas.py       所有结构化数据（Pydantic）
  llm.py           统一调用层：CLI 与 API 两种传输
  prompts.py       角色 system prompt
  context.py       目录树/检索/片段读取/引用校验
  orchestrator.py  讨论编排
  execute.py       拆任务、确认、实现、验收
  gitops.py        隔离目录与改动范围检查
  progress.py      讨论和执行的进度记录
  room.py          联机房间：邀请码、加密连接、请求转发
  node.py          开房、加入、共享模型、替别人跑请求
  remote.py        讨论和验收调用联机成员的模型
  patch.py         别人的改动写入前的检查
  cluster.py       集群模式的工位
  generators.py    图片和音频生成器
  assets.py        素材任务
  settings.py      无人值守设置
  gui.py           本机图形界面的后端
  web/index.html   图形界面
  setup_env.py     检测可用模型、写 .env
  render.py        Markdown + HTML 方案渲染
evals/
  smoke_test.py    讨论阶段的冒烟测试，不调用模型
  execute_test.py  执行阶段测试：真实临时 git 仓库 + 假模型
  room_test.py     联机测试：真实的本机加密连接 + 假模型
  team_test.py     三种协作方式、素材、本地模型的测试
skills/
  install.ps1      安装/卸载（Windows）
  install.sh       安装/卸载（macOS / Linux）
  aidiscuss/
    SKILL.md       Agent Skill 主文件
    reference.md   参数、角色、产物、故障排查
    runtime.conf   项目根与解释器路径（install.ps1 生成，已 gitignore）
    scripts/       跨平台包装脚本（ps1 / cmd / sh）
requirements/
  _template.md     需求文档模板（真实需求文档默认被 gitignore）
AGENTS.md          项目级 agent 约定（PowerShell 5.1、UTF-8 BOM 等）
```
## 测试

```powershell
.\.venv\Scripts\python.exe evals\smoke_test.py
.\.venv\Scripts\python.exe evals\execute_test.py
.\.venv\Scripts\python.exe evals\room_test.py
.\.venv\Scripts\python.exe evals\team_test.py
```

推送后，GitHub 会在 Windows、macOS、Linux 上各跑一遍。卡住超过 4 分钟会打印停在哪再退出。

mock 掉模型调用，验证编排、引用校验、去重、渲染、落盘全链路，不消耗额度。

## 性能参考

走 CLI 时单次讨论调用约 20~90 秒（CLI 有启动与探路开销）。一轮内 4 个角色并行，
`--rounds 3` 的完整讨论约 **40~60 分钟**。

## 已知限制

- `discuss` 只出方案；全部由本机写代码时逐个任务进行，有联机成员时才并行；不支持不是 git 的仓库
- 模型验收不能代替你自己看 diff，尤其是没有测试覆盖的部分
- `claude` 和 `agy` 按各自的文档接入，2026-12-28 因本机账号状态没有实际跑通验证
- macOS / Linux 只跑过自动测试，还没用真实模型实测，见[支持的系统](#支持的系统)
- 联机只在一台电脑上用两个独立进程实测过，还没有用两台电脑或跨公网测过；`claude` 的共享因账号问题没有实测
- ComfyUI 用一个 SDXL 系模型实际出过图（6 GB 显存，一张约 4 分钟，含加载模型）；命令行生成器和音乐模型只用假程序测过
- 几家同时验收只用假模型测过
- 集群不保留文件的可执行权限变化
- 一次小需求的试跑里，讨论加执行用了 18 次模型调用，单个 agent 只要 1 次。小改动直接让一个 agent 做更划算
- 上下文按字符预算截断，超大仓库可能漏掉相关文件（调 `AIDISCUSS_CONTEXT_BUDGET`）
- 历史按 `AIDISCUSS_HISTORY_BUDGET` 整条裁剪（从最早开始丢）；被裁掉的发言，其反例在最终判定表里会显示为 `unknown`
- `skeptic` 反例跨轮次去重按文本归一化，**语义相同但措辞不同**的反例不会合并，会各占一行（judge 虽会在理由里指出「与 CE-x 是同一问题」，但不会自动合并）
- 走 CLI 时无法控制 `temperature`
- `agy` 的 `gpt-oss-120b` 偶发服务端容量不足（503）

## 修复记录

### 1. 反例判定对不齐

**症状**：`_counterexample_rows()` 用 `ce.scenario.strip()` 精确匹配 judge 的判定，
但 judge 会用自己的话复述场景，两边文本不相等  实测 10 条反例**全部退化为 `unknown`**。

```
judgment.counterexample_verdicts[0].scenario
  = "render_html 抛出未捕获异常导致 run_discussion 中断、_persist 未执行"
skeptic.counterexamples[0].scenario
  = "render_html 渲染时抛异常，run_discussion 崩溃，已有产物丢失"
```

**修法**：`prompts.index_counterexamples()` 给每条反例编稳定编号 `CE-1`、`CE-2`，
`render_history()` 把编号渲染进发言（`- [CE-1] 场景: `），judge 按编号返回判定；
`_counterexample_rows()` 改为**编号优先、文本兜底**（旧数据没有 id 时仍能工作）。

**验证**：真实讨论中判定对齐从 `0/10` 提升到 `8/8`，判定有区分度（5 valid / 3 invalid）。

这轮讨论的 judge 自己就给出过这条判定 

> `scenario 转义后与 counterexample_verdicts 原始字典键失配导致 valid/invalid 全部退化为 unknown`  判定：**valid**

它预判了这个 bug，却因为同样的原因没能对上号。

### 2. 去重会丢掉后续轮次的判定

**症状**：`_counterexample_rows` 用 `scenario` 文本做 `seen` 去重。若同一反例在第二轮才被
judge 判定，而第一轮的同名记录先入为主，**带判定的新记录会被当作重复丢弃**。

**修法**：去重按**归一化文本**（折叠空白 + 小写）分组；同组内若后来的记录带了判定、
而先前的没有，就用新记录替换。

**顺带修的**：只要有任意一条判定带编号，就**禁用文本兜底**  否则同一 scenario 文本
会把判定误套给其它编号的记录。文本兜底现在只服务于无编号的历史数据。

### 3. 多行文本被浏览器折叠

**症状**：`_html_proposals` / `_html_claims` / `_html_bullets` 输出的自由文本里，
换行与缩进会被浏览器按默认 `white-space` 规则折叠成单行，多行方案和代码片段排版丢失。

这是由讨论里的 `CE-3` / `CE-7` 两条反例发现的（judge 判为 `valid`）。

**修法**：新增 `.freetext { white-space: pre-wrap; }`，三处自由文本容器都带上该类。

### 4. verdict 样式类是死代码

CSS 里定义了 `.verdict-valid` / `.verdict-invalid`，但 `_html_table()` 对所有单元格
一律只做 `_esc()`，两个类名从未被引用，判定只能以纯文本呈现。

**修法**：引入 `_Raw` 标记类型，`_cell()` 对已自行转义的片段直接注入；
判定列改为 `<span class="verdict-valid">valid</span>`。

### 5. 写盘异常保护不一致

`plan.html` 写入有 `try/except OSError`，但紧随其后的 `meta.json` 没有 
磁盘满或权限问题时，异常会从 `_persist` 抛出，留下一个缺文件的半成品目录。

**修法**：`_persist` 的所有写盘统一走 `_write_text()`，逐个隔离。

### 6. `_title()` 省略号失效

`cleaned[:limit] + ("" if len(cleaned) > limit else "")` 两个分支都是空串，
超过 60 字的标题被静默截断且无省略提示。这是早先用 PowerShell here-string
写文件时 `` 被吞掉导致的，已修复。