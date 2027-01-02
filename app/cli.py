"""命令行入口。"""
from __future__ import annotations

import asyncio
import ctypes
import os
import signal
import sys
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from .config import MULTI_ROLES, aliases_of, build_exec_roles, build_models, build_roles, load_dotenv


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

def _at_terminal() -> bool:
    """有没有人在终端前。Windows 上空设备也会被 isatty 当成终端，所以要问控制台。"""
    if not sys.stdin or not sys.stdin.isatty():
        return False
    if sys.platform != "win32":
        return True
    mode = ctypes.c_ulong()
    handle = ctypes.windll.kernel32.GetStdHandle(-10)
    return bool(ctypes.windll.kernel32.GetConsoleMode(ctypes.c_void_p(handle), ctypes.byref(mode)))


app = typer.Typer(add_completion=False, help="多模型代码方案讨论与执行")
console = Console()

ROOT = Path(__file__).resolve().parent.parent


def _stop_cleanly() -> None:
    """被 kill 或终端关闭时按 Ctrl+C 处理，否则正在跑的模型进程会留在后台继续改文件。

    nohup 启动时系统已经设成忽略挂断，保持不变。
    """
    for name in ("SIGTERM", "SIGHUP"):
        number = getattr(signal, name, None)
        if number is not None and signal.getsignal(number) is signal.SIG_DFL:
            signal.signal(number, lambda *_: signal.raise_signal(signal.SIGINT))


if sys.platform != "win32":
    _stop_cleanly()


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


def _aliases(roles: dict[str, str]) -> list[str]:
    """这些角色一共用到哪些模型。"""
    return list(dict.fromkeys(a for value in roles.values() for a in aliases_of(value)))


def _use_roles(models: dict, defaults: dict[str, str], overrides: list[str]) -> dict[str, str]:
    """应用 --role，并把用到的联机成员模型加进注册表。"""
    from .remote import add_remote_models, split_alias
    from .room import RoomError

    defaults = dict(defaults)
    for item in overrides:
        role, _, alias = item.partition("=")
        if role not in defaults or not alias:
            console.print(f"--role 写法不对: {item}，可用角色: {', '.join(defaults)}",
                          style="red", markup=False)
            raise typer.Exit(code=2)
        if role not in MULTI_ROLES and len(aliases_of(alias)) > 1:
            console.print(f"{role} 只能填一个模型；能填几个的是 {'、'.join(MULTI_ROLES)}",
                          style="red", markup=False)
            raise typer.Exit(code=2)
        os.environ[f"ROLE_{role.upper()}"] = alias  # 编排器从环境变量读角色
        defaults[role] = alias
    try:
        add_remote_models(models, _aliases(defaults))
    except RoomError as exc:
        console.print(str(exc), style="red", markup=False)
        raise typer.Exit(code=3) from exc
    fixed = [r for r in ("splitter",) if split_alias(defaults.get(r, ""))]
    if fixed:
        console.print(f"{'、'.join(fixed)} 要直接读写你的仓库，只能用本机模型",
                      style="red", markup=False)
        raise typer.Exit(code=2)
    remote = sorted(alias for alias in _aliases(defaults) if split_alias(alias))
    if remote:
        console.print(
            f"需求和相关代码会发给 {'、'.join(remote)}，经房主转发，由那边的模型服务商处理。",
            style="yellow", markup=False,
        )
    return defaults


def _require_models(models: dict, roles: dict[str, str]) -> None:
    """角色用到的模型必须能找到；不真实调用，账号问题由 setup / doctor 检查。"""
    problems: list[str] = []
    for role, alias in [(r, a) for r, value in roles.items()
                        for a in aliases_of(value) or [value]]:
        spec = models.get(alias)
        if spec is None:
            problems.append(f"{role} 配置的模型 {alias} 不存在")
        elif spec.is_remote:
            continue
        elif spec.is_cli and not spec.ready:
            problems.append(f"{role} 用的 {alias} 没找到命令行程序")
        elif not spec.ready:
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
        [], "--role", help="这一次换用别的模型，例如 skeptic=笔记本/codex，可重复"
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
    team: str = typer.Option(
        "", "--team", help="可以分派任务的其他电脑，逗号分隔，如 笔记本/codex；auto = 所有在线的"
    ),
    remote: str = typer.Option(
        "", "--remote", help="集群模式共用的 git 远端名，如 origin；会往上推送 aidiscuss/ 分支"
    ),
    role: list[str] = typer.Option(
        [], "--role", help="这一次换用别的模型，例如 skeptic=笔记本/codex，可重复"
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
    members = _team(team)

    from .execute import split_session
    from .orchestrator import Usage

    path = _run_step(
        split_session(
            session, models=models, roles=roles,
            checks=check, setup=setup_command, usage=Usage(), team=members, remote=remote,
        )
    )
    console.print(f"任务清单: [cyan]{path}[/cyan]")
    console.print("看过之后运行 approve 确认，再运行 execute。")


@app.command()
def approve(
    session: Path = typer.Option(..., "--session", "-s", help="会话目录"),
) -> None:
    """由人确认任务清单。只接受在终端里亲自输入，或预先设好的自动确认。"""
    from . import settings

    models = _boot()
    session = _session_dir(session)
    auto = settings.enabled("approve")
    if not auto and not _at_terminal():
        console.print("[red]approve 必须由人在终端窗口里运行，不能由脚本或 AI 代为确认。[/red]")
        console.print("Windows 上请用 PowerShell 或 cmd 窗口，不要用 Git Bash。")
        console.print("不想每次确认的话，由你自己在终端里运行 unattended approve on。")
        raise typer.Exit(code=2)

    from .execute import TASKS_FILE, TASKS_MD, _read_json, approve_session, call_range

    if (session / TASKS_MD).is_file():
        console.print((session / TASKS_MD).read_text(encoding="utf-8"), markup=False)
        roles = build_exec_roles()
        low, high = call_range(len(_read_json(session / TASKS_FILE)["tasks"]),
                               len(aliases_of(roles["reviewer"])))
        console.rule()
        console.print(
            f"写代码: {roles['coder']}  验收: {roles['reviewer']}  "
            f"预计模型调用 {low}~{high} 次"
        )
        unknown = [r for r in ("coder", "reviewer")
                   if any(a not in models for a in aliases_of(roles[r]))]
        if unknown:
            console.print(f"[yellow]{', '.join(unknown)} 的模型配置有误，执行前请运行 setup[/yellow]")

    def ask(text: str) -> str:
        console.print(text, end="", markup=False)
        return input()

    from .execute import ExecuteError, GitError

    try:
        done = approve_session(session, ask=None if auto else ask)
    except (ExecuteError, GitError) as exc:
        console.print(str(exc), style="red", markup=False)
        raise typer.Exit(code=2) from exc
    except EOFError:
        done = False
    if done and auto:
        console.print("[green]已按你的无人值守设置自动确认[/green]")
    else:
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
        [], "--role", help="这一次换用别的模型，例如 skeptic=笔记本/codex，可重复"
    ),
) -> None:
    """按确认过的清单实现、检查、验收。只改独立分支，可重复运行以续跑。"""
    models = _boot()
    session = _session_dir(session)
    _execute(models, session, role, allow_same_family)


def _team(names: str) -> dict:
    """--team 指定的联机成员。"""
    if not names.strip():
        return {}
    from .remote import list_team
    from .room import RoomError

    try:
        online = list_team()
    except RoomError as exc:
        console.print(str(exc), style="red", markup=False)
        raise typer.Exit(code=3) from exc
    able = {n: a for n, a in online.items() if {"code", "task"} & set(a["kinds"])}
    if names.strip() == "auto":
        if not able:
            console.print("[yellow]现在没有能写代码的电脑在线，全部由本机完成。[/yellow]")
        return able
    wanted = [n.strip() for n in names.split(",") if n.strip()]
    missing = [n for n in wanted if n not in able]
    if missing:
        console.print(f"{'、'.join(missing)} 不在线，或没有共享写代码的能力。"
                      f"目前可用：{'、'.join(able) or '无'}", style="red", markup=False)
        raise typer.Exit(code=3)
    return {n: able[n] for n in wanted}


def _show_diff(title: str, diff: str) -> bool:
    """别人写的代码要在这台电脑上运行，先让人看完整改动。"""
    console.rule(title)
    console.print(diff, markup=False, highlight=False)
    console.print("检查命令会在你的电脑上运行上面的代码。输入 yes 同意: ", end="", markup=False)
    try:
        return input().strip().lower() == "yes"
    except EOFError:
        return False


def _execute(models: dict, session: Path, role: list[str], allow_same_family: bool) -> None:
    from .remote import connect, list_team
    from .room import RoomError

    configured = build_exec_roles()
    everyone = [r for r in role if r.startswith("coder=") and "/" in r]  # 全部交给同一个成员
    roles = _use_roles(models, {r: configured[r] for r in ("coder", "reviewer")},
                       [r for r in role if r not in everyone])
    _require_models(models, roles)

    from .execute import RESULT_FILE, TASKS_FILE, _read_json, assign_all, execute_session
    from .orchestrator import Usage

    if everyone:
        _friendly(assign_all, session, everyone[-1].partition("=")[2])
    team, client = {}, None
    path = session / TASKS_FILE
    if path.is_file() and any(t.get("assignee") for t in _read_json(path)["tasks"]):
        try:  # 连不上也能继续：已经取回来的改动可以先处理
            client = connect()
            team = list_team(client)
        except RoomError as exc:
            console.print(f"{exc}。分给其他电脑的任务先放着。", style="yellow", markup=False)
    usage = Usage()
    status = _run_step(
        execute_session(
            session, models=models, roles=roles, usage=usage,
            allow_same_family=allow_same_family, team=team, client=client,
            confirm=_show_diff if _at_terminal() else None,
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
    from .patch import PatchError

    try:
        return asyncio.run(coro)
    except (ExecuteError, GitError, LLMError, PatchError) as exc:
        console.print(str(exc), style="red", markup=False)
        if retry_hint:
            console.print(retry_hint)
        raise typer.Exit(code=2) from exc
    except KeyboardInterrupt:
        console.print("[yellow]已停止[/yellow]")
        if retry_hint:
            console.print(retry_hint)
        raise typer.Exit(code=130) from None


@app.command("run")
def run_everything(
    requirement: str = typer.Option("", "--requirement", "-r", help="需求描述"),
    file: Optional[Path] = typer.Option(None, "--file", "-f", help="从文件读取需求"),
    repo: Path = typer.Option(".", "--repo", help="代码仓库路径"),
    check: list[str] = typer.Option([], "--check", help="检查命令，可重复"),
    setup_command: list[str] = typer.Option([], "--setup", help="准备命令，可重复"),
    no_check: bool = typer.Option(False, "--no-check", help="确实没有可用的检查命令"),
    rounds: int = typer.Option(2, "--rounds", min=1, max=6, help="最大讨论轮次"),
    out: Optional[Path] = typer.Option(None, "--out", help="输出目录（默认 sessions/）"),
    team: str = typer.Option("", "--team", help="可以分派任务的其他电脑；auto = 所有在线的"),
    remote: str = typer.Option("", "--remote", help="集群模式共用的 git 远端名"),
    allow_same_family: bool = typer.Option(False, "--allow-same-family"),
    role: list[str] = typer.Option(
        [], "--role", help="这一次换用别的模型，例如 skeptic=笔记本/codex，可重复"
    ),
) -> None:
    """从讨论一直做到完成。没有打开自动确认时，拆完任务会停下等你确认。"""
    from . import settings
    from .execute import approve_session, split_session
    from .orchestrator import Usage, run_discussion

    models = _boot()
    text = Path(file).read_text(encoding="utf-8-sig") if file else requirement
    if not text.strip():
        console.print("[red]必须提供 --requirement 或 --file[/red]")
        raise typer.Exit(code=2)
    if not check and not no_check:
        console.print("[red]请用 --check 给出检查命令；确实没有的话加 --no-check[/red]")
        raise typer.Exit(code=2)
    known = {**build_roles(), **build_exec_roles()}
    names = {item.partition("=")[0] for item in role}
    if names - set(known):
        console.print(f"[red]没有这些角色: {', '.join(names - set(known))}[/red]")
        raise typer.Exit(code=2)
    later = [r for r in role if r.partition("=")[0] in build_exec_roles()]
    discuss_roles = _use_roles(models, build_roles(), [r for r in role if r not in later])
    split_roles = _use_roles(models, {"splitter": known["splitter"]},
                             [r for r in later if r.startswith("splitter=")])
    # 写代码和验收的模型也先查一遍，免得讨论完了才发现用不了
    exec_roles = _use_roles(models, {r: known[r] for r in ("coder", "reviewer")},
                            [r for r in later if r.startswith("reviewer=")
                             or (r.startswith("coder=") and "/" not in r)])
    _require_models(models, {**discuss_roles, **split_roles, **exec_roles})
    members = _team(team)

    async def first_half() -> Path:
        _, folder = await run_discussion(
            repo=Path(repo).resolve(), requirement=text, models=models, max_rounds=rounds,
            out_dir=out)
        await split_session(folder, models=models, roles=split_roles, checks=check,
                            setup=setup_command, usage=Usage(), team=members, remote=remote)
        return folder

    session = _run_step(first_half())
    console.print(f"任务清单: [cyan]{session / 'tasks.md'}[/cyan]")
    if not settings.enabled("approve"):
        console.print("没有打开自动确认。看过清单后运行 approve，再运行 execute。")
        raise typer.Exit(code=4)
    approve_session(session, ask=None)
    console.print("已按你的无人值守设置自动确认。")
    _execute(models, session, [r for r in later if not r.startswith("splitter=")], allow_same_family)


assets_app = typer.Typer(help="素材：列清单、生成、挑选、复制进项目")
app.add_typer(assets_app, name="assets")


def _generators(remote: bool = True) -> dict:
    """本机的生成器，加上在线成员共享的。"""
    from .generators import load_generators
    from .remote import remote_generators
    from .room import RoomError

    _boot()
    found = load_generators()
    if remote:
        try:
            found.update(remote_generators())
        except RoomError:
            pass
    return found


def _friendly(func, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
    from .execute import ExecuteError, GitError, LLMError

    try:
        return func(*args, **kwargs)
    except (ExecuteError, GitError, LLMError) as exc:
        console.print(str(exc), style="red", markup=False)
        raise typer.Exit(code=2) from exc


@assets_app.command("plan")
def assets_plan(
    requirement: str = typer.Option("", "--requirement", "-r", help="要哪些素材"),
    file: Optional[Path] = typer.Option(None, "--file", "-f", help="从文件读取"),
    session: Optional[Path] = typer.Option(None, "--session", "-s", help="根据已有的讨论会话来列"),
    repo: Path = typer.Option(".", "--repo", help="素材要放进的项目"),
    out: Optional[Path] = typer.Option(None, "--out", help="输出目录（默认 sessions/）"),
) -> None:
    """根据需求或讨论结论列出素材清单。"""
    models = _boot()
    spec = models[build_exec_roles()["splitter"]]
    from .assets import plan_assets
    from .execute import load_session
    from .orchestrator import _new_session_dir

    text = Path(file).read_text(encoding="utf-8-sig") if file else requirement
    if session:
        session = _session_dir(session)
        data = _friendly(load_session, session)
        repo = data["repo"]
        text = f"{data['requirement']}\n\n# 已确定的方案\n{data['judgment'].final_approach}\n\n{text}"
    elif text.strip():
        session = _new_session_dir("素材 " + text, out)
    else:
        console.print("[red]必须提供 --requirement、--file 或 --session[/red]")
        raise typer.Exit(code=2)
    path = _run_step(plan_assets(session, Path(repo).resolve(), text, spec=spec,
                                 generators=_friendly(_generators)))
    console.print(f"素材清单: [cyan]{path}[/cyan]\n看过之后运行 assets approve，再运行 assets make。")


@assets_app.command("approve")
def assets_approve(session: Path = typer.Option(..., "--session", "-s")) -> None:
    """由人确认素材清单。只接受在终端里亲自输入，或预先设好的自动确认。"""
    from . import settings
    from .assets import ASSETS_MD, approve_assets

    _boot()
    session = _session_dir(session)
    auto = settings.enabled("approve")
    if not auto and not _at_terminal():
        console.print("[red]要由人在终端窗口里确认，不能由脚本或 AI 代为确认。[/red]")
        raise typer.Exit(code=2)
    if (session / ASSETS_MD).is_file():
        console.print((session / ASSETS_MD).read_text(encoding="utf-8"), markup=False)

    def ask(text: str) -> str:
        console.print(text, end="", markup=False)
        return input()

    if not _friendly(approve_assets, session, ask=None if auto else ask):
        console.print("[yellow]没有确认[/yellow]")
        raise typer.Exit(code=1)
    console.print("[green]已确认[/green]")


@assets_app.command("make")
def assets_make(
    session: Path = typer.Option(..., "--session", "-s"),
    use: str = typer.Option("", "--use", help="优先用哪个生成器，如 codex-image、笔记本/sdxl"),
    only: str = typer.Option("", "--only", help="只重做这一条"),
    note: str = typer.Option("", "--note", help="重做时的修改意见"),
) -> None:
    """生成还缺的素材，可重复运行。"""
    from .assets import make_assets

    generators = _friendly(_generators)
    if use and use not in generators:
        console.print(f"没有生成器 {use}，可用: {'、'.join(generators)}", style="red", markup=False)
        raise typer.Exit(code=2)
    session = _session_dir(session)
    status = _run_step(make_assets(session, generators, prefer=use, only=only, note=note))
    console.print("已生成，可以在界面里挑选，或用 assets pick 选中" if status == "done"
                  else "[yellow]有的没有生成成功，重新运行会接着做[/yellow]")
    if status != "done":
        raise typer.Exit(code=1)


@assets_app.command("pick")
def assets_pick(
    session: Path = typer.Option(..., "--session", "-s"),
    item: str = typer.Option("", "--item", help="素材编号；不填则每条都选第一个"),
    name: str = typer.Option("", "--file", help="文件名"),
) -> None:
    """选中要用的文件。"""
    from .assets import choose, view

    session = _session_dir(session)
    for row in _friendly(view, session)["items"]:
        if item and row["id"] != item:
            continue
        chosen = name or (row["files"][0]["name"] if row["files"] else "")
        if chosen:
            _friendly(choose, session, row["id"], chosen)
            console.print(f"{row['id']}: {chosen}", markup=False)


@assets_app.command("export")
def assets_export(
    session: Path = typer.Option(..., "--session", "-s"),
    overwrite: bool = typer.Option(False, "--overwrite", help="覆盖项目里的同名文件"),
) -> None:
    """把选中的素材复制进项目。"""
    from .assets import export_assets

    for line in _friendly(export_assets, _session_dir(session), overwrite=overwrite):
        console.print(line, markup=False)


@assets_app.command("generators")
def assets_generators() -> None:
    """列出可用的生成器。"""
    table = Table("名称", "种类", "说明")
    for item in _friendly(_generators).values():
        table.add_row(item.alias, item.kind, item.note)
    console.print(table)


@app.command("unattended")
def unattended(
    name: str = typer.Argument("", help="设置名；不填则列出全部"),
    value: str = typer.Argument("", help="on 或 off"),
) -> None:
    """查看或修改无人值守设置。只能由人在终端里改。"""
    from . import settings

    _boot()
    current = settings.load()
    if not name:
        table = Table("设置", "现在", "作用")
        for key, text in settings.OPTIONS.items():
            table.add_row(key, "[green]开[/green]" if current[key] else "关", text)
        console.print(table)
        return
    if name not in settings.OPTIONS or value not in ("on", "off"):
        console.print("[red]用法: unattended <设置名> on|off[/red]")
        raise typer.Exit(code=2)
    if value == "on":
        if not _at_terminal():
            console.print("[red]要由人在终端窗口里打开，不能由脚本或 AI 代劳。[/red]")
            raise typer.Exit(code=2)
        console.print(f"{settings.OPTIONS[name]}。输入 yes 打开: ", end="", markup=False)
        if input().strip().lower() != "yes":
            raise typer.Exit(code=1)
    settings.save({name: value == "on"})
    console.print("已保存")


@app.command()
def gui(
    no_browser: bool = typer.Option(False, "--no-browser", help="只显示网址，不自动打开浏览器"),
) -> None:
    """打开图形界面：看进度、开房间、和其他电脑协作。"""
    _boot()
    from .gui import run_gui

    run_gui(lambda text: console.print(text, markup=False, soft_wrap=True), not no_browser)


@app.command("setup")
def setup_cmd(
    dry_run: bool = typer.Option(False, "--dry-run", help="只检测和显示，不写 .env"),
) -> None:
    """检测这台电脑上能用的模型，并自动分配角色。换电脑或换账号后运行一次。"""
    _boot()
    from .config import local_specs, suggest_roles
    from .setup_env import find_local_models, probe_all, update_env

    console.print("正在逐个真实调用，最多约 2 分钟…")
    if not local_specs():
        found = find_local_models()
        if found:  # 只写进配置，不自动分配重要角色
            os.environ["LOCAL_MODEL"] = found[0]
            console.print(f"发现本地模型：{'、'.join(found[:6])}，先接入 {found[0]}", markup=False)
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
    values = {f"{a.upper()}_TRANSPORT": spec.transport for a, spec in available.items()
              if not a.startswith("local")}
    if os.environ.get("LOCAL_MODEL") and "local" in available:
        values["LOCAL_MODEL"] = os.environ["LOCAL_MODEL"]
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
            ok = spec.ready
            status = "[green]Key 已设置[/green]" if ok else f"[red]缺少 {spec.api_key_env}[/red]"
        table.add_row(spec.alias, spec.transport, spec.describe()[:70], status)
    console.print(table)

    from .setup_env import probe

    roles = {**build_roles(), **build_exec_roles()}
    used = sorted(alias for alias in _aliases(roles) if alias in models)
    console.print(f"[dim]实际会用到: {', '.join(used)}[/dim]")

    async def check() -> list:
        return await asyncio.gather(*(probe(alias) for alias in used))

    failed = [alias for alias in _aliases(roles) if alias not in models]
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
        specs = [models.get(a) for a in aliases_of(alias)]
        table.add_row(
            role,
            alias,
            "\n".join(spec.transport if spec else "-" for spec in specs),
            "\n".join(spec.describe()[:46] if spec else "未定义" for spec in specs),
        )
    console.print(table)


if __name__ == "__main__":
    app()
