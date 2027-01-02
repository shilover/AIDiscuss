"""把别人传来的改动写进隔离目录之前的检查。

改动统一表示成 {相对路径: 新内容}，None 表示删除。联机成员回传的文件、从远端分支取回的
提交，都先变成这种形式，通过检查后再整批写入。
"""
from __future__ import annotations

import base64
import os
import re
import shutil
import stat
from pathlib import Path

from pydantic import BaseModel, Field

from .room import find_secrets

Changes = dict[str, "bytes | None"]

MAX_TOTAL = 20_000_000
# 会让 git 或托管平台自动执行东西的文件，远程改动一律不许碰
_RISKY = re.compile(
    r"(^|/)(\.git[^/]*|\.husky|\.github|\.gitlab-ci\.ya?ml|\.circleci|\.travis\.yml|"
    r"azure-pipelines\.ya?ml|jenkinsfile|\.pre-commit-config\.yaml|lefthook\.ya?ml)(/|$)",
    re.IGNORECASE,
)
_DEVICE = re.compile(r"^(con|prn|aux|nul|com\d|lpt\d)(\.|$)", re.IGNORECASE)


class PatchError(RuntimeError):
    """改动不能接受。内容会作为返工意见发回去，所以不含本机路径。"""


class PatchFile(BaseModel):
    path: str
    action: str = "write"
    content: str = ""


class CodePatch(BaseModel):
    files: list[PatchFile] = Field(default_factory=list)
    summary: str = ""


def to_changes(patch: CodePatch) -> Changes:
    changes: Changes = {}
    for item in patch.files:
        path = re.sub(r"^(\./)+", "", item.path.strip().replace("\\", "/"))
        if path in changes:
            raise PatchError(f"{path} 出现了两次")
        if item.action not in ("write", "delete"):
            raise PatchError(f"{path} 的 action 只能是 write 或 delete")
        changes[path] = None if item.action == "delete" else item.content.encode("utf-8")
    return changes


def risky_path(path: str, hooks_dir: str = "") -> str:
    """返回不能接受的原因，没问题则为空。"""
    parts = path.split("/")
    if not path or path.startswith("/") or ":" in path or "\\" in path or "\0" in path:
        return "路径不合法"
    if any(p in ("", ".", "..") or p != p.rstrip(". ") or _DEVICE.match(p) for p in parts):
        return "路径不合法"
    if _RISKY.search(path):
        return "会被自动执行的配置，不能由其他电脑修改"
    if hooks_dir and (path + "/").lower().startswith(hooks_dir.lower().rstrip("/") + "/"):
        return "这是 git 钩子目录，不能由其他电脑修改"
    return ""


def check(changes: Changes, allowed: set[str], workdir: Path, hooks_dir: str = "") -> None:
    """不合格就抛 PatchError。allowed 和路径都相对 workdir。"""
    if not changes:
        raise PatchError("没有产生任何改动")
    if sum(len(data or b"") for data in changes.values()) > MAX_TOTAL:
        raise PatchError("改动太大")
    for path, data in changes.items():
        reason = risky_path(path, hooks_dir)
        if reason:
            raise PatchError(f"{path}：{reason}")
        if path not in allowed:
            raise PatchError(f"改了不允许改的文件: {path}")
        target = workdir / path
        _refuse_links(workdir, target, path)
        if data is None and not target.is_file():
            raise PatchError(f"要删除的 {path} 不存在")
        if data is not None and find_secrets(data.decode("utf-8", "replace")):
            raise PatchError(f"{path} 里疑似有密钥")


def _refuse_links(workdir: Path, target: Path, path: str) -> None:
    """路径上任何一级是链接，写入就可能落到隔离目录外面。"""
    current = workdir
    for part in target.relative_to(workdir).parts:
        current = current / part
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            return
        # Windows 的目录联接不是符号链接，但带"重解析点"标记
        reparse = getattr(info, "st_file_attributes", 0) & 0x400
        if stat.S_ISLNK(info.st_mode) or reparse:
            raise PatchError(f"{path} 经过了链接，不能写入")
        if current == target and not stat.S_ISREG(info.st_mode):
            raise PatchError(f"{path} 不是普通文件")


def apply(changes: Changes, workdir: Path) -> None:
    """写入全部改动。每次都写完整内容，中途断了重做一遍即可。"""
    for path, data in changes.items():
        target = workdir / path
        if data is None:
            target.unlink(missing_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_file() and b"\r\n" in target.read_bytes() and b"\r\n" not in data and b"\0" not in data:
            data = data.replace(b"\n", b"\r\n")  # 保持原来的换行符，否则整份文件都算改了
        # 换掉文件而不是原地写：原文件可能和别处是同一份（硬链接）
        temporary = target.with_name(f".{target.name}.aidiscuss-tmp")
        temporary.write_bytes(data)
        if target.is_file():
            shutil.copymode(target, temporary)
        os.replace(temporary, target)


def dump(changes: Changes) -> dict[str, str | None]:
    return {p: None if d is None else base64.b64encode(d).decode() for p, d in changes.items()}


def load(data: dict[str, str | None]) -> Changes:
    return {p: None if d is None else base64.b64decode(d) for p, d in data.items()}
