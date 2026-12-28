"""集群模式的工位：电脑主人授权一个本机仓库，别人就能把任务派过来。

工位在自己的隔离目录里用自己的模型写代码、跑自己的检查，然后推送到共用的远端分支。
别人只能给任务内容；仓库、模型、检查命令、远端都由主人登记，请求里不能指定。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from . import gitops, patch
from .config import build_models, runtime_dir
from .gitops import GitError, git
from .llm import LLMError, PlainError, complete, run_blocking
from .prompts import SYSTEM, render_task
from .room import ALIAS
from .schemas import Task

BRANCH = r"aidiscuss/[A-Za-z0-9._-]{1,80}"
LOCAL_FIXES = 1  # 自己的检查没过时，先在本机改几次再交


@dataclass(frozen=True)
class Workspace:
    name: str
    repo: str
    coder: str
    remote: str = "origin"
    checks: tuple[str, ...] = ()
    setup: tuple[str, ...] = ()


class TaskOrder(BaseModel):
    """派给工位的内容。"""

    task: Task
    background: str = ""
    counterexamples: str = ""
    feedback: list[str] = Field(default_factory=list)
    base: str
    base_branch: str
    branch: str
    previous: str = ""  # 返工时上一次交的提交


class TaskReport(BaseModel):
    commit: str
    summary: str = ""
    checks: str = ""


# ---------------------------------------------------------------- 登记


def _file() -> Path:
    return runtime_dir() / "workspaces.json"


def load_workspaces() -> dict[str, Workspace]:
    try:
        rows = json.loads(_file().read_text(encoding="utf-8"))
        return {
            r["name"]: Workspace(**{**r, "checks": tuple(r["checks"]), "setup": tuple(r["setup"])})
            for r in rows
        }
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def save_workspace(item: Workspace) -> None:
    if not re.fullmatch(ALIAS, item.name):
        raise LLMError("工位名只能用小写字母、数字、横线，最多 20 个")
    repo = Path(item.repo)
    if not repo.is_absolute() or not repo.is_dir():
        raise LLMError("请填写仓库的完整路径")
    try:
        root, _ = gitops.repo_root(repo)
        remote_id(root, item.remote)
    except GitError as exc:
        raise LLMError(str(exc)) from exc
    spec = build_models().get(item.coder)
    if spec is None or not spec.can_write:
        raise LLMError(f"{item.coder} 不能在仓库里写代码，请换 deepseek、codex 或 claude")
    rows = {**load_workspaces(), item.name: item}
    _store(rows)


def remove_workspace(name: str) -> None:
    rows = load_workspaces()
    rows.pop(name, None)
    _store(rows)


def _store(rows: dict[str, Workspace]) -> None:
    path = _file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps([asdict(w) for w in rows.values()], ensure_ascii=False, indent=2),
                    encoding="utf-8")


def remote_id(root: Path, remote: str) -> str:
    """远端仓库的指纹，用来判断两边是不是同一个项目。不暴露网址，里面可能有令牌。"""
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,60}", remote) or remote.startswith("-"):
        raise GitError("远端名不对")
    url = git(root, "remote", "get-url", remote).strip()
    text = url.replace("\\", "/")
    text = re.sub(r"^\w+://", "", text)
    text = re.sub(r"^[^/@]*@", "", text)
    text = re.sub(r"^([^/:]{2,}):(?!\d+/)", r"\1/", text)  # git@host:a/b -> host/a/b
    text = re.sub(r"(\.git)?/*$", "", text).lower()
    return hashlib.sha256(text.encode()).hexdigest()[:16]


async def check_workspace(item: Workspace) -> str:
    """能连上远端、模型可用。返回仓库指纹。"""
    root, _ = gitops.repo_root(Path(item.repo))
    spec = build_models().get(item.coder)
    if spec is None or not spec.ready:
        raise LLMError(f"{item.coder} 现在不能用")
    await run_blocking(git, root, "ls-remote", "--heads", item.remote)
    return remote_id(root, item.remote)


# ---------------------------------------------------------------- 干活


def _worktree(root: Path, branch: str) -> Path:
    configured = os.environ.get("AIDISCUSS_WORKTREE_ROOT", "").strip()
    base = Path(configured).expanduser() if configured else root.parent / ".aidiscuss-wt"
    return base / f"{root.name}-{branch.split('/', 1)[1]}"


def check_order(order: TaskOrder) -> None:
    """请求来自别人，逐项核对后才用。"""
    if not re.fullmatch(r"[0-9a-f]{40,64}", order.base):
        raise LLMError("基线提交不对")
    if order.previous and not re.fullmatch(r"[0-9a-f]{40,64}", order.previous):
        raise LLMError("上一次的提交不对")
    for name in (order.branch, order.base_branch):
        if not re.fullmatch(BRANCH, name) or ".." in name or name.endswith((".", ".lock")):
            raise LLMError("分支名不对")
    paths = order.task.files + order.task.new_files
    if not paths:
        raise LLMError("任务没有列出要改的文件")
    for path in paths:
        reason = patch.risky_path(path)
        if reason:
            raise LLMError(f"{path}：{reason}")


def is_rework(item: Workspace, order: TaskOrder) -> bool:
    """确实是在返工这个工位自己刚交过的结果。"""
    if not order.previous or not re.fullmatch(BRANCH, order.branch):
        return False
    try:
        root, _ = gitops.repo_root(Path(item.repo))
        tree = _worktree(root, order.branch)
        return tree.is_dir() and gitops.head(tree) == order.previous
    except GitError:
        return False


async def run_order(
    item: Workspace, order: TaskOrder, *,
    on_start: Callable[[subprocess.Popen], None] | None = None,
    cancelled: Callable[[], bool] = lambda: False,
) -> TaskReport:
    """在工位里完成一个任务并推送，返回提交号。"""
    check_order(order)
    spec = build_models().get(item.coder)
    if spec is None or not spec.can_write or not spec.ready:
        raise PlainError(f"工位的模型 {item.coder} 现在不能用")
    root, prefix = gitops.repo_root(Path(item.repo))
    tree = _worktree(root, order.branch)
    workdir = tree / prefix if prefix else tree
    allowed = {prefix + p for p in order.task.files + order.task.new_files}
    try:
        await run_blocking(_prepare, root, tree, item, order)
        fresh = not order.previous
        if fresh and item.setup:
            ok, output = await run_blocking(_run, list(item.setup), workdir, Path(item.repo))
            if not ok:
                raise LLMError(f"工位的准备命令失败：\n{output}")
        noise = gitops.changed_files(tree)
        head = gitops.head(tree)
        feedback = list(order.feedback)
        for attempt in range(LOCAL_FIXES + 1):
            if cancelled():
                raise LLMError("已取消")
            summary = await complete(spec, SYSTEM["coder"], _prompt(order, feedback),
                                     cwd=workdir, write=True, on_start=on_start)
            gitops.undo_agent_commits(tree, head)
            changed = gitops.changed_files(tree) - noise
            extra = (changed - allowed) & gitops.new_files(tree)
            if extra:
                gitops.discard(tree, extra)
            outside = sorted(changed - allowed - extra)
            if outside:
                feedback = [f"改了不允许改的文件，请恢复原样: {', '.join(outside)}"]
                continue
            if cancelled():
                raise LLMError("已取消")
            ok, output = await run_blocking(_run, list(item.checks), workdir, Path(item.repo))
            if ok:
                break
            feedback = [f"检查命令没有通过：\n{output}"]
        else:
            raise LLMError("工位没能完成：" + feedback[0][:1500])

        files = (gitops.changed_files(tree) - noise) & allowed
        if not files:
            raise PlainError("没有产生任何改动")
        _check_result(tree, files, allowed)
        gitops.stage(tree, files)
        commit = gitops.commit(tree, f"{order.task.id} {order.task.title}".strip())
        if cancelled():
            raise LLMError("已取消")
        await run_blocking(
            git, root, "push", "--quiet", item.remote, f"{commit}:refs/heads/{order.branch}")
        return TaskReport(commit=commit, summary=summary.strip()[-1500:],
                          # 命令和原始输出可能带本机路径，只报结果
                          checks=f"{len(item.checks)} 条检查命令都通过" if item.checks
                          else "工位没有登记检查命令")
    except GitError as exc:
        raise LLMError(f"工位的 git 操作失败：{exc}") from exc


def _check_result(tree: Path, files: set[str], allowed: set[str]) -> None:
    """推送之前再查一遍：不能带出密钥、链接和会被自动执行的配置。"""
    changes = {f: (tree / f).read_bytes() if (tree / f).is_file() else None for f in files}
    existing = {f: d for f, d in changes.items() if d is not None}
    if existing:
        try:
            patch.check(existing, allowed, tree, hooks_dir(tree))
        except patch.PatchError as exc:
            raise LLMError(f"没有推送：{exc}") from exc


def hooks_dir(tree: Path) -> str:
    """仓库自己指定的钩子目录（相对路径），没有就为空。"""
    path = git(tree, "config", "core.hooksPath", check=False).strip().replace("\\", "/")
    return "" if not path or Path(path).is_absolute() else re.sub(r"^(\./)+", "", path)


def _run(commands: list[str], cwd: Path, repo: Path) -> tuple[bool, str]:
    from .execute import run_commands  # 避免循环导入

    return run_commands(commands, cwd, repo)


def _prepare(root: Path, tree: Path, item: Workspace, order: TaskOrder) -> None:
    start = order.previous or order.base
    branches = [order.base_branch, *([order.branch] if order.previous else [])]
    refs = [f"+refs/heads/{b}:refs/remotes/{item.remote}/{b}" for b in branches]
    git(root, "fetch", "--quiet", item.remote, *refs)
    if git(root, "rev-parse", "--is-shallow-repository", check=False).strip() == "true":
        git(root, "fetch", "--quiet", "--unshallow", item.remote)
    if not git(root, "cat-file", "-t", start, check=False).strip() == "commit":
        raise PlainError("远端没有这个任务的基线提交，两边可能不是同一个仓库")
    # 只接受约定分支上的提交，不能随便指一个版本让工位运行
    tip = f"refs/remotes/{item.remote}/{order.branch if order.previous else order.base_branch}"
    if git(root, "merge-base", start, tip, check=False).strip() != start:
        raise LLMError("指定的提交不在约定的分支上")
    if tree.is_dir():
        if gitops.current_branch(tree) != order.branch:
            raise PlainError("工位的隔离目录被占用")
        git(tree, "reset", "--hard", "--quiet", start)
        return
    tree.parent.mkdir(parents=True, exist_ok=True)
    git(root, "worktree", "prune")
    git(root, "worktree", "add", "-B", order.branch, str(tree), start)


def _prompt(order: TaskOrder, feedback: list[str]) -> str:
    text = "\n".join([
        order.background, "", "# 你的任务", render_task(order.task), "",
        "# 必须防住的反例", order.counterexamples or "（无）",
    ])
    if feedback:
        text += "\n\n# 返工\n你上一次的改动还在当前目录里，请在它的基础上修正这些问题：\n" + "\n".join(
            f"- {f}" for f in feedback)
    return text


def clean_worktrees(item: Workspace) -> int:
    """删掉工位里已经推送、没有未提交改动的隔离目录。"""
    root, _ = gitops.repo_root(Path(item.repo))
    folder = _worktree(root, "aidiscuss/x").parent
    count = 0
    for tree in folder.glob(f"{root.name}-*") if folder.is_dir() else []:
        branch = gitops.current_branch(tree)
        if not re.fullmatch(BRANCH, branch) or gitops.changed_files(tree):
            continue
        pushed = git(root, "rev-parse", "-q", "--verify", f"refs/remotes/{item.remote}/{branch}",
                     check=False).strip()
        if pushed and pushed == gitops.head(tree):
            git(root, "worktree", "remove", "--force", str(tree))
            count += 1
    shutil.rmtree(folder, ignore_errors=True) if folder.is_dir() and not any(folder.iterdir()) else None
    return count
