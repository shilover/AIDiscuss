"""命令行入口。"""
from __future__ import annotations

import asyncio
import ctypes
import os
import sys
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from .config import build_exec_roles, build_models, build_roles, load_dotenv


def _setup_console() -> None:
    """Windows 控制台默认是 GBK，会把中文输出打乱，这里强制 UTF-8。"""
    if sys.platform == "win32":
        try:
            ctypes.windll.kernel32.SetConsoleOutputCP(65001)
            ctypes.windll.kernel32.SetConsoleCP(65001)
        except Exception:  # noqa: BLE001
            pass
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError):
            pass


_setup_console()

app = typer.Typer(add_completion=False, help="多模型代码方案讨论与执行")
console = Console()

ROOT = Path(__file__).resolve().parent.parent


def _drop_own_pythonpath() -> None:
    """包装脚本靠 PYTHONPATH 找到本程序；不能再传给检查命令，
    否则目标项目的测试可能导入到本程序的 app 包。"""
    kept = [
        item
        for item in os.environ.get("PYTHONPATH", "").split(os.pathsep)
        if item and Path(item).resolve() != ROOT
    ]
    if kept:
        os.environ["PYTHONPATH"] = os.pathsep.join(kept)
    else:
        os.environ.pop("PYTHONPATH", None)


_drop_own_pythonpath()


def _boot() -> dict:
    load_dotenv(ROOT / ".env")
    return build_models()


def _use_roles(models: dict, defaults: dict[str, str], overrides: list[str]) -> dict[str, str]:
    """应用 --role，并把用到的联机成员模型加进注册表。"""
    from .remote import add_remote_models, split_alias
    from .room import RoomError

    for item in overrides:
        role, _, alias = item.partition("=")
        if role not in defaults or not alias:
            console.print(f"--role 写法不对: {item}，可用角色: {', '.join(defaults)}",
                          style="red", markup=False)
            raise typer.Exit(code=2)
        os.environ[f"ROLE_{role.upper()}"] = alias  # 编排器从环境变量读角色
        defaults[role] = alias
    try:
        add_remote_models(models, list(defaults.values()))
    except RoomError as exc:
        console.print(str(exc), style="red", markup=False)
        raise typer.Exit(code=3) from exc
    fixed = [r for r in ("splitter", "coder") if split_alias(defaults.get(r, ""))]
    if fixed:
        console.print(f"{'、'.join(fixed)} 要直接读写你的仓库，只能用本机模型",
                      style="red", markup=False)
        raise typer.Exit(code=2)
    remote = sorted({alias for alias in defaults.values() if split_alias(alias)})
    if remote:
        console.print(
            f"需求和相关代码会发给 {'、'.join(remote)}，经房主转发，由对方的模型服务商处理。",
            style="yellow", markup=False,
        )
    return defaults


def _require_models(models: dict, roles: dict[str, str]) -> None:
    """角色用到的模型必须能找到；不真实调用，账号问题由 setup / doctor 检查。"""
    problems: list[str] = []
    for role, alias in roles.items():
        spec = models.get(alias)
        if spec is None:
            problems.append(f"{role} 配置的模型 {alias} 不存在")
        elif spec.is_remote:
            continue
        elif spec.is_cli and not spec.cli_available():
            problems.append(f"{role} 用的 {alias} 没找到命令行程序")
        elif not spec.is_cli and not spec.api_key:
            problems.append(f"{role} 用的 {alias} 缺少 {spec.api_key_env}")
    if problems:
        for problem in problems:
            console.print(f"[red]{problem}[/red]")
        console.print("运行 `setup` 子命令会检测这台电脑能用的模型并重新分配角色。")
        raise typer.Exit(code=3)


def _session_dir(session: Path) -> Path:
    session = session.expanduser().resolve()
    if not session.is_dir():
        console.print(f"[red]会话目录不存在: {session}[/red]")
        raise typer.Exit(code=2)
    return session


@app.command()
def discuss(
    requirement: str = typer.Option("", "--requirement", "-r", help="需求描述"),
    file: Optional[Path] = typer.Option(None, "--file", "-f", help="从文件读取需求"),
    repo: Path = typer.Option(".", "--repo", help="待讨论的代码仓库路径"),
    rounds: int = typer.Option(3, "--rounds", min=1, max=6, help="最大讨论轮次"),
    out: Optional[Path] = typer.Option(None, "--out", help="输出目录（默认 sessions/）"),
    no_scout: bool = typer.Option(
        False, "--no-scout", help="跳过 LLM 选文件，只用关键词检索"
    ),
    resume: Optional[Path] = typer.Option(
        None, "--resume", help="从已有会话目录续跑（读它的 state.json，忽略 --requirement/--repo）"
    ),
    context_budget: Optional[int] = typer.Option(
        None, "--context-budget", help="材料包字符预算；默认取 AIDISCUSS_CONTEXT_BUDGET 或 60000"
    ),
    history_budget: Optional[int] = typer.Option(
        None, "--history-budget", help="交叉质询/主持人可见的历史字符预算；0=不限制"
    ),
    with_minutes: bool = typer.Option(
        False, "--with-minutes", help="把完整讨论纪要也写进 plan（默认不写，只留 transcript.jsonl）"
    ),
    plan_scope: str = typer.Option(
        "latest",
        "--plan-scope",
        help="方案第2~4节取哪些发言：latest=每个角色只取最终立场；all=所有轮次",
    ),
    role: list[str] = typer.Option(
        [], "--role", help="这一次换用别的模型，例如 skeptic=李四/codex，可重复"
    ),
) -> None:
    """针对一个功能改动，组织多个模型讨论并产出落地方案。"""
    models = _boot()

    text = requirement
    if file:
        text = Path(file).read_text(encoding="utf-8-sig")
    if plan_scope not in ("all", "latest"):
        console.print(f"[red]--plan-scope 只能是 all 或 latest，收到: {plan_scope}[/red]")
        raise typer.Exit(code=2)

    if not text.strip() and resume is None:
        console.print("[red]必须提供 --requirement 或 --file（或 --resume）[/red]")
        raise typer.Exit(code=2)

    repo_path = Path(repo).resolve()
    if resume is None and not repo_path.is_dir():
        console.print(f"[red]仓库路径不存在: {repo_path}[/red]")
        raise typer.Exit(code=2)

    if resume is not None:
        resume = resume.resolve()
        has_state = (resume / "state.json").is_file()
        has_transcript = (resume / "transcript.jsonl").is_file()
        if not has_state and not has_transcript:
            console.print(
                f"[red]续跑目录里既没有 state.json 也没有 transcript.jsonl: {resume}[/red]"
            )
            raise typer.Exit(code=2)

    _require_models(models, _use_roles(models, build_roles(), role))

    from .orchestrator import run_discussion

    _, session_dir = _run_step(
        run_discussion(
            repo=repo_path,
            requirement=text,
            models=models,
            max_rounds=rounds,
            out_dir=out,
            use_scout=not no_scout,
            resume_dir=resume,
            context_budget=context_budget,
            history_budget=history_budget,
            include_minutes=with_minutes,
            plan_scope=plan_scope,
        )
    )

    console.rule("[bold green]完成")
    console.print(f"方案: [cyan]{session_dir / 'plan.md'}[/cyan]")
    html_path = session_dir / "plan.html"
    if html_path.is_file():
        console.print(f"HTML: [cyan]{html_path}[/cyan]")
    else:
        console.print("[yellow]plan.html 未生成，详见上方警告[/yellow]")


@app.command()
def split(
    session: Path = typer.Option(..., "--session", "-s", help="discuss 产出的会话目录"),
    check: list[str] = typer.Option(
        [], "--check", help="每个任务完成后都要通过的命令，可重复；{repo} 代表原仓库路径"
    ),
    setup_command: list[str] = typer.Option(
        [], "--setup", help="在隔离目录里准备环境的命令，例如 npm ci，可重复"
    ),
    no_check: bool = typer.Option(False, "--no-check", help="确实没有可用的检查命令"),
    role: list[str] = typer.Option(
        [], "--role", help="这一次换用别的模型，例如 skeptic=李四/codex，可重复"
    ),
) -> None:
    """把讨论出的方案拆成任务清单，供你确认。"""
    models = _boot()
    session = _session_dir(session)
    if not check and not no_check:
        console.print("[red]请用 --check 给出检查命令，例如 --check \"npm test\"[/red]")
        console.print("确实没有的话加 --no-check，但只剩模型验收，可靠性会低很多。")
        raise typer.Exit(code=2)
    roles = _use_roles(models, {"splitter": build_exec_roles()["splitter"]}, role)
    _require_models(models, roles)

    from .execute import split_session
    from .orchestrator import Usage

    path = _run_step(
        split_session(
            session, models=models, roles=roles,
            checks=check, setup=setup_command, usage=Usage(),
        )
    )
    console.print(f"任务清单: [cyan]{path}[/cyan]")
    console.print("看过之后运行 approve 确认，再运行 execute。")


@app.command()
def approve(
    session: Path = typer.Option(..., "--session", "-s", help="会话目录"),
) -> None:
    """由人确认任务清单。只接受在终端里亲自输入。"""
    models = _boot()
    session = _session_dir(session)
    if not sys.stdin.isatty():
        console.print("[red]approve 必须由人在终端窗口里运行，不能由脚本或 AI 代为确认。[/red]")
        console.print("Windows 上请用 PowerShell 或 cmd 窗口，不要用 Git Bash。")
        raise typer.Exit(code=2)

    from .execute import TASKS_FILE, TASKS_MD, _read_json, approve_session, call_range

    if (session / TASKS_MD).is_file():
        console.print((session / TASKS_MD).read_text(encoding="utf-8"), markup=False)
        roles = build_exec_roles()
        low, high = call_range(len(_read_json(session / TASKS_FILE)["tasks"]))
        console.rule()
        console.print(
            f"写代码: {roles['coder']}  验收: {roles['reviewer']}  "
            f"预计模型调用 {low}~{high} 次"
        )
        unknown = [r for r in ("coder", "reviewer") if roles[r] not in models]
        if unknown:
            console.print(f"[yellow]{', '.join(unknown)} 的模型配置有误，执行前请运行 setup[/yellow]")

    def ask(text: str) -> str:
        console.print(text, end="", markup=False)
        return input()

    from .execute import ExecuteError, GitError

    try:
        done = approve_session(session, ask=ask)
    except (ExecuteError, GitError) as exc:
        console.print(str(exc), style="red", markup=False)
        raise typer.Exit(code=2) from exc
    except EOFError:
        done = False
    console.print("[green]已确认[/green]" if done else "[yellow]没有确认，未做任何改动[/yellow]")
    if not done:
        raise typer.Exit(code=1)


@app.command()
def execute(
    session: Path = typer.Option(..., "--session", "-s", help="已确认的会话目录"),
    allow_same_family: bool = typer.Option(
        False, "--allow-same-family", help="允许写代码和验收用同一厂家的模型"
    ),
    role: list[str] = typer.Option(
        [], "--role", help="这一次换用别的模型，例如 skeptic=李四/codex，可重复"
    ),
) -> None:
    """按确认过的清单实现、检查、验收。只改独立分支，可重复运行以续跑。"""
    models = _boot()
    session = _session_dir(session)
    configured = build_exec_roles()
    roles = _use_roles(models, {r: configured[r] for r in ("coder", "reviewer")}, role)
    _require_models(models, roles)

    from .execute import RESULT_FILE, execute_session
    from .orchestrator import Usage

    usage = Usage()
    status = _run_step(
        execute_session(
            session, models=models, roles=roles, usage=usage,
            allow_same_family=allow_same_family,
        ),
        retry_hint="修好后重新运行同一条 execute 命令，会从断点继续。",
    )
    console.rule()
    console.print(f"结果: [cyan]{session / RESULT_FILE}[/cyan]")
    console.print(f"[dim]成本：{usage.summary()}[/dim]")
    if status != "done":
        console.print("[yellow]有需要你处理的问题，详见 result.md[/yellow]")
        raise typer.Exit(code=1)


def _run_step(coro, retry_hint: str = ""):  # noqa: ANN001, ANN202
    """运行协程，把可预期的错误显示成一句话而不是堆栈。"""
    from .execute import ExecuteError, GitError, LLMError

    try:
        return asyncio.run(coro)
    except (ExecuteError, GitError, LLMError) as exc:
        console.print(str(exc), style="red", markup=False)
        if retry_hint:
            console.print(retry_hint)
        raise typer.Exit(code=2) from exc
    except KeyboardInterrupt:
        console.print("[yellow]已停止[/yellow]")
        if retry_hint:
            console.print(retry_hint)
        raise typer.Exit(code=130) from None


@app.command()
def gui(
    no_browser: bool = typer.Option(False, "--no-browser", help="只显示网址，不自动打开浏览器"),
) -> None:
    """打开图形界面：看进度、开房间、和朋友共用模型。"""
    _boot()
    from .gui import run_gui

    run_gui(lambda text: console.print(text, markup=False, soft_wrap=True), not no_browser)


@app.command("setup")
def setup_cmd(
    dry_run: bool = typer.Option(False, "--dry-run", help="只检测和显示，不写 .env"),
) -> None:
    """检测这台电脑上能用的模型，并自动分配角色。换电脑或换账号后运行一次。"""
    _boot()
    from .config import suggest_roles
    from .setup_env import probe_all, update_env

    console.print("正在逐个真实调用，最多约 2 分钟…")
    results = asyncio.run(probe_all())
    table = Table("模型", "接入方式", "结果")
    for item in results:
        state = "[green]可用[/green]" if item.ok else "[red]不可用[/red]  "
        table.add_row(
            item.alias,
            item.spec.transport if item.spec else "-",
            state + ("" if item.ok else _escape(item.detail)),
        )
    console.print(table)

    available = {r.alias: r.spec for r in results if r.ok and r.spec}
    if not available:
        console.print("[red]没有可用的模型。[/red]请安装并登录 claude、codex、dsh、agy 中至少一个，")
        console.print("或在 .env 里填写 API Key。装在特殊位置的，用 CLAUDE_PATH / CODEX_PATH /")
        console.print("DSH_PATH / AGY_PATH 指明完整路径。")
        raise typer.Exit(code=3)

    roles = suggest_roles(available)
    table = Table("角色", "模型")
    for role, alias in roles.items():
        table.add_row(role, alias)
    console.print(table)
    if len({spec.family for spec in available.values()}) == 1:
        console.print("[yellow]只有一家模型可用：能运行，但互相挑错的效果会打折扣。[/yellow]")
    if "coder" not in roles:
        console.print("[yellow]没有能写代码的模型（需要 dsh、codex 或 claude 命令行），只能用 discuss。[/yellow]")

    if dry_run:
        return
    values = {f"{a.upper()}_TRANSPORT": spec.transport for a, spec in available.items()}
    values.update({f"ROLE_{role.upper()}": alias for role, alias in roles.items()})
    values["AIDISCUSS_WORKING_MODELS"] = ",".join(available)  # 界面只列实测能用的
    update_env(ROOT / ".env", values)
    console.print(f"已写入 [cyan]{ROOT / '.env'}[/cyan]（原文件备份为 .env.bak）")


def _escape(text: str) -> str:
    from rich.markup import escape

    return escape(text)


@app.command()
def doctor() -> None:
    """检查模型端点（本地 CLI 或云端 API）是否可用。"""
    models = _boot()

    table = Table("别名", "传输", "端点", "状态")
    for spec in models.values():
        if spec.is_cli:
            ok = spec.cli_available()
            status = "[green]CLI 就绪[/green]" if ok else "[red]找不到命令[/red]"
        else:
            ok = bool(spec.api_key)
            status = "[green]Key 已设置[/green]" if ok else f"[red]缺少 {spec.api_key_env}[/red]"
        table.add_row(spec.alias, spec.transport, spec.describe()[:70], status)
    console.print(table)

    from .setup_env import probe

    roles = {**build_roles(), **build_exec_roles()}
    used = sorted(alias for alias in set(roles.values()) if alias in models)
    console.print(f"[dim]实际会用到: {', '.join(used)}[/dim]")

    async def check() -> list:
        return await asyncio.gather(*(probe(alias) for alias in used))

    failed = [alias for alias in set(roles.values()) if alias not in models]
    for item in asyncio.run(check()):
        if item.ok:
            console.print(f"[green]OK  {item.alias} 连通（{item.spec.transport}）[/green]")
        else:
            failed.append(item.alias)
            console.print(f"[red]FAIL {item.alias}: {_escape(item.detail)}[/red]")
    if failed:
        console.print("运行 `setup` 子命令可以换成这台电脑能用的模型。")
        raise typer.Exit(code=1)


@app.command("models")
def models_cmd() -> None:
    """显示当前的模型与角色分配。"""
    models = _boot()
    roles = {**build_roles(), **build_exec_roles()}
    table = Table("角色", "模型别名", "传输", "端点")
    for role, alias in roles.items():
        spec = models.get(alias)
        table.add_row(
            role,
            alias,
            spec.transport if spec else "-",
            (spec.describe()[:46] if spec else "未定义"),
        )
    console.print(table)


if __name__ == "__main__":
    app()
