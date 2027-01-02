# AGENTS.md

本仓库是 **AIDiscuss**  多模型代码方案讨论与执行（Python 3.11+ / typer / pydantic）。

## 常用命令

```powershell
.\.venv\Scripts\python.exe evals\smoke_test.py        # 冒烟测试，不调用模型
.\.venv\Scripts\python.exe evals\execute_test.py      # 执行阶段测试，不调用模型，约 1 分钟
.\.venv\Scripts\python.exe evals\room_test.py         # 联机和界面测试，不调用模型，约半分钟
.\.venv\Scripts\python.exe evals\team_test.py         # 协作方式、素材、本地模型测试，不调用模型，约 1 分钟
.\.venv\Scripts\python.exe -m app.cli setup           # 实测可用模型并写 .env
.\.venv\Scripts\python.exe -m app.cli doctor          # 真实调用各端点体检（1~3 分钟）
.\.venv\Scripts\python.exe -m app.cli models          # 角色 -> 模型分配
.\.venv\Scripts\python.exe -m app.cli discuss --repo <仓库> --file <需求.md>
powershell -ExecutionPolicy Bypass -File skills\install.ps1   # 安装 skill
```

## 约定

- 本机是 **Windows PowerShell 5.1（没有 pwsh）**；`.ps1` 文件必须存为 **UTF-8 with BOM**，
  否则中文会被按 GBK 解析导致语法错误。读写文本用 `-Encoding UTF8`。
- CLI 入口强制 UTF-8 控制台输出。
- `.env` 控制模型传输与角色分配，参考 `.env.example`；`ROLE_*` 只能填注册表里的别名。
- 改动 CLI / 编排 / 渲染后跑一次 `evals\smoke_test.py`；改动执行、git、模型调用、安装后再跑 `evals\execute_test.py`；改动联机、界面、进度后跑 `evals\room_test.py`；改动协作、素材、生成器后跑 `evals\team_test.py`。四个可以同时跑。
- 代码、脚本和说明里不能写死本机路径、用户名或某个账号才有的模型；程序位置走 `resolve_cli`，角色分配走 `setup`。
- 所有使用说明（安装、命令、模板用法、排障）统一写进 `README.md`；改动说明时同步更新英文版 `README.en.md`，不要另建说明文档。
- `discuss` 只产出方案，不改目标仓库。`execute` 只在人用 `approve` 确认后，于独立 worktree 和分支里改代码，不合并。只有清单里写明了共用远端时，才推送 `aidiscuss/` 开头的分支。agent 不得代替用户确认，也不得打开任何无人值守设置（包括改 `settings.json` 或调用界面接口）。
- 联机只面向用户自己的几台电脑，文案里不要出现和别人协作的说法。程序核实不了对面是谁，所以房间里发来的内容仍一律不可信：替其他电脑跑只用 `isolated=True`（登记的工位除外），改动写入前必须经过 `app/patch.py`，界面只用 `textContent` 显示，本机路径和原始报错不发出去。用本机账号的模型只能给本人的电脑用（`Shared.account`），新增模型通道时要标对。agent 不得代替用户确认"都是自己的电脑"、开启共享、同意请求或打开自动同意。