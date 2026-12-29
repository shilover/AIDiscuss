"""execute 用到的 git 操作：独立 worktree、改动范围检查、提交。

所有路径都用相对仓库根的正斜杠形式。
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

from .llm import run_process

GIT_TIMEOUT = 300
# agent 跑测试时常见的缓存，不算改动
JUNK_PARTS = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
JUNK_SUFFIXES = (".pyc", ".pyo")


class GitError(RuntimeError):
    pass


def git(cwd: Path, *args: str, check: bool = True) -> str:
    # 文件名里的 [ ] * 按字面处理；check-ignore 不支持这个选项
    command = args[0]
    for before, item in zip(args[::2], args[2::2]):  # 跳过前面的 -c 名=值
        if before != "-c":
            break
        command = item
    literal = [] if command == "check-ignore" else ["--literal-pathspecs"]
    # 暂存、取回这类操作不触发钩子：钩子可能调用工作目录里刚写入、还没人看过的脚本
    hooks = [] if command in ("commit", "push", "worktree", "config") else [
        "-c", f"core.hooksPath={os.devnull}"]
    argv = [
        "git", *literal, *hooks,
        "-c", "core.quotepath=false", "-c", "core.longpaths=true", *args,
    ]
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    try:
        code, out, err = run_process(argv, cwd=cwd, env=env, timeout=GIT_TIMEOUT)
    except FileNotFoundError as exc:
        raise GitError("找不到 git，请先安装并加入 PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise GitError(f"git {command} 超过 {GIT_TIMEOUT} 秒没有结束") from exc
    if check and code != 0:
        detail = (err or out).decode("utf-8", errors="replace").strip()[-600:]
        raise GitError(f"git {' '.join(args[:2])} 失败: {detail}")
    return out.decode("utf-8", errors="replace")


def git_bytes(cwd: Path, *args: str) -> bytes:
    """读取文件内容用，不解码。"""
    code, out, err = run_process(["git", "-c", "core.quotepath=false", *args], cwd=cwd,
                                 timeout=GIT_TIMEOUT)
    if code != 0:
        raise GitError(f"git {args[0]} 失败: {err.decode('utf-8', 'replace').strip()[-300:]}")
    return out


def remote_changes(cwd: Path, base: str, commit: str) -> dict[str, bytes | None]:
    """两个提交之间改了哪些文件，返回 {路径: 新内容}，删除为 None。只接受普通文件。"""
    if git(cwd, "merge-base", base, commit).strip() != base:
        raise GitError("交回的提交不是从约定的基线开始的")
    fields = git(cwd, "diff", "--raw", "-z", "--no-abbrev", "--no-renames", base, commit).split("\0")
    changes: dict[str, bytes | None] = {}
    for meta, path in zip(fields[::2], fields[1::2]):
        _, new_mode, _, blob, _ = meta.lstrip(":").split(" ")
        if new_mode == "000000":
            changes[path] = None
            continue
        if new_mode not in ("100644", "100755"):
            raise GitError(f"{path} 不是普通文件")
        if int(git(cwd, "cat-file", "-s", blob)) > 20_000_000:
            raise GitError(f"{path} 太大")
        changes[path] = git_bytes(cwd, "cat-file", "blob", blob)
    return changes


def repo_root(path: Path) -> tuple[Path, str]:
    """返回 (仓库根, path 相对仓库根的前缀，形如 "sub/dir/" 或 "")。"""
    try:
        top = git(path, "rev-parse", "--show-toplevel").strip()
        prefix = git(path, "rev-parse", "--show-prefix").strip()
    except GitError as exc:
        raise GitError(f"{path} 不是 git 仓库，execute 需要 git 才能隔离改动") from exc
    return Path(top), prefix


def head(cwd: Path) -> str:
    try:
        return git(cwd, "rev-parse", "--verify", "HEAD").strip()
    except GitError as exc:
        raise GitError("仓库还没有任何提交，请先提交一次") from exc


def current_branch(cwd: Path) -> str:
    return git(cwd, "symbolic-ref", "--short", "-q", "HEAD", check=False).strip()


def is_junk(path: str) -> bool:
    return path.endswith(JUNK_SUFFIXES) or bool(JUNK_PARTS & set(path.split("/")))


def changed_files(cwd: Path) -> set[str]:
    """相对 HEAD 有变化的文件（含未跟踪、已删除；不含被忽略的和缓存）。cwd 须为仓库根。

    不用 git status：autocrlf 下只改了换行符的文件内容没变，status 仍会列出来。
    """
    tracked = git(cwd, "diff", "HEAD", "--name-only", "--no-renames", "--no-ext-diff", "-z")
    untracked = git(cwd, "ls-files", "--others", "--exclude-standard", "-z")
    names = tracked.split("\0") + untracked.split("\0")
    return {name for name in names if name and not is_junk(name)}


def files_between(cwd: Path, old: str, new: str) -> set[str]:
    names = git(cwd, "diff", "--name-only", "--no-renames", "--no-ext-diff", "-z", old, new)
    return {name for name in names.split("\0") if name}


def new_files(cwd: Path) -> set[str]:
    """HEAD 里没有的文件，不管有没有暂存过。"""
    staged = git(
        cwd, "diff", "HEAD", "--name-only", "--no-renames", "--diff-filter=A", "-z"
    )
    untracked = git(cwd, "ls-files", "--others", "--exclude-standard", "-z")
    return {name for name in (staged + untracked).split("\0") if name}


def is_ignored(cwd: Path, path: str) -> bool:
    return bool(git(cwd, "check-ignore", "--", path, check=False).strip())


def fingerprint(cwd: Path) -> str:
    """仓库当前状态，用来确认执行期间用户的工作区没被动过。"""
    return "\n".join(
        [
            head(cwd),
            current_branch(cwd),
            git(cwd, "status", "--porcelain=v1", "-uall"),
            git(cwd, "diff", "HEAD", "--stat"),
        ]
    )


def add_worktree(repo: Path, path: Path, branch: str, base: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    git(repo, "worktree", "add", "-b", branch, str(path), base)


def branch_exists(repo: Path, branch: str) -> bool:
    ref = f"refs/heads/{branch}"
    return bool(git(repo, "rev-parse", "-q", "--verify", ref, check=False).strip())


def undo_agent_commits(cwd: Path, expected: str) -> bool:
    """agent 自己提交了就退回到预期提交，改动保留在工作区。返回是否发生过。"""
    if head(cwd) == expected:
        return False
    git(cwd, "reset", "--mixed", "-q", expected)
    return True


def stage(cwd: Path, files: set[str]) -> None:
    git(cwd, "reset", "-q")
    if files:
        git(cwd, "add", "-A", "--", *sorted(files))


def staged_diff(cwd: Path, *, binary: bool = False) -> str:
    args = ["diff", "--cached", "--no-ext-diff", "--no-color", "--relative"]
    return git(cwd, *args, *(["--binary"] if binary else []))


def commit(cwd: Path, message: str) -> str:
    """提交已暂存的改动。仓库的提交钩子照常执行。"""
    identity: list[str] = []
    if not git(cwd, "config", "user.email", check=False).strip():
        # 别人的机器上可能没配 git 身份，只对这次提交补一个
        identity = ["-c", "user.name=AIDiscuss", "-c", "user.email=aidiscuss@localhost"]
    git(cwd, *identity, "commit", "-q", "-m", message)
    return head(cwd)


def discard(cwd: Path, files: set[str]) -> None:
    """把 worktree 里的这些文件恢复到 HEAD；未跟踪的删掉。"""
    git(cwd, "reset", "-q")
    tracked = {
        name
        for name in git(cwd, "ls-files", "-z", "--", *sorted(files)).split("\0")
        if name
    } if files else set()
    if tracked:
        git(cwd, "checkout", "-q", "HEAD", "--", *sorted(tracked))
    for name in files - tracked:
        target = cwd / name
        if target.is_file() or target.is_symlink():
            target.unlink()
