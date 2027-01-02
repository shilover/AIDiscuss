"""方案之后的执行阶段：拆任务 -> 人确认 -> 实现 + 检查 + 验收。

改动只发生在独立的 worktree 和分支里，不合并、不推送。
能用程序判断的（改了哪些文件、检查是否通过、提交是否被动过）都不问模型。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import subprocess
import tempfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator

from rich.console import Console

from . import gitops, patch, progress, settings
from .cluster import TaskOrder, TaskReport, hooks_dir, remote_id
from .config import ModelSpec, aliases_of
from .context import validate_evidence
from .gitops import GitError
from .patch import Changes, CodePatch, PatchError
from .llm import LLMError, complete, complete_json, extract_json, run_blocking, run_process
from .orchestrator import Usage, _headline, _load_history, _load_legacy_state
from .prompts import SYSTEM, index_counterexamples, render_speech, render_task
from .remote import request
from .room import RoomClient, RoomError
from .schemas import Judgment, ReviewIssue, ReviewReport, Speech, Task, TaskPlan

console = Console()

TASKS_FILE = "tasks.json"
TASKS_MD = "tasks.md"
APPROVAL_FILE = "approval.json"
EXEC_STATE_FILE = "execute_state.json"
RESULT_FILE = "result.md"
LOG_DIR = "execute"
CODE_APPROVALS = "code_approvals.json"

MAX_TASKS = 6
MAX_REWORK = 2          # 每个任务最多返工次数
REMOTE_FILES_LIMIT = 120_000  # 附给联机验收者的文件全文上限
DIFF_LIMIT = 60_000     # 交给验收者的 diff 字符上限
OUTPUT_TAIL = 4_000     # 检查输出只保留末尾
DEFAULT_ANSWER = "由实现者按最小改动自行判断，并在说明里写清楚选择"


OMITTED = "（太大或不是文本，没有附上）"


class ExecuteError(RuntimeError):
    """需要用户处理才能继续的问题，直接显示给用户。"""


class Refused(RuntimeError):
    """人看过改动后不同意。不自动返工，免得白花对方的额度。"""


class NeedsHuman(RuntimeError):
    """别人写的代码要先给人看过才能运行。"""


# ---------------------------------------------------------------- 读写


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _write_json(path: Path, data: Any) -> None:
    # 先写临时文件再替换，中断时不会留下半个状态文件
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_session(session: Path) -> dict[str, Any]:
    """读取讨论会话：需求、仓库、发言、裁决、成立的反例。"""
    if not (session / "judgment.json").is_file():
        raise ExecuteError(f"{session} 里没有 judgment.json，请先跑完 discuss")
    if (session / "state.json").is_file():
        state = _read_json(session / "state.json")
    elif (session / "transcript.jsonl").is_file():
        state = _load_legacy_state(session)
    else:
        raise ExecuteError(f"{session} 不是完整的讨论会话")
    history = _load_history(state.get("history", []))
    judgment = Judgment(**_read_json(session / "judgment.json"))
    valid_ids = {v.id for v in judgment.counterexample_verdicts if v.verdict == "valid"}
    return {
        "requirement": state["requirement"],
        "repo": Path(state["repo"]),
        "history": history,
        "judgment": judgment,
        "counterexamples": [
            {k: item[k] for k in ("id", "scenario", "failure", "evidence")}
            for item in index_counterexamples(history)
            if item["id"] in valid_ids
        ],
    }


# ---------------------------------------------------------------- 拆任务


def _normalize(path: str) -> str:
    path = path.strip().strip("`").replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path


def _path_problem(path: str) -> str | None:
    parts = path.split("/")
    if not path or path.startswith("/") or ":" in path or ".." in parts:
        return f"路径不合法或越出仓库: {path!r}"
    # Windows 和 macOS 不分大小写，Windows 还会忽略末尾的点和空格
    if any(part.rstrip(". ").lower() == ".git" for part in parts):
        return f"不能修改 .git: {path}"
    if gitops.is_junk(path):
        return f"缓存文件不会被提交，不要列进任务: {path}"
    return None


def validate_plan(
    plan: TaskPlan, repo: Path, valid_ids: set[str], team: dict[str, Any] | None = None
) -> list[str]:
    """检查任务清单并就地规范路径；返回问题列表，空表示可用。"""
    problems: list[str] = []
    if not plan.tasks:
        return ["没有任何任务"]
    if len(plan.tasks) > MAX_TASKS:
        problems.append(f"任务有 {len(plan.tasks)} 个，最多 {MAX_TASKS} 个，请把需求拆小")

    tracked = {n for n in gitops.git(repo, "ls-files", "-z").split("\0") if n}
    by_lower = {name.lower(): name for name in tracked}
    created: set[str] = set()
    seen: set[str] = set()
    for task in plan.tasks:
        label = task.id or "（缺编号）"
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,20}", task.id):
            problems.append(f"任务编号只能用字母数字: {task.id!r}")
        if task.id in seen:
            problems.append(f"任务编号重复: {task.id}")
        # 串行执行，所以依赖必须排在前面；这也排除了循环依赖
        for dep in task.depends_on:
            if dep not in seen:
                problems.append(f"{label} 依赖的 {dep} 不存在或排在它后面")
        seen.add(task.id)
        if not task.goal.strip() or not task.acceptance:
            problems.append(f"{label} 缺少目标或验收标准")
        if not task.files and not task.new_files:
            problems.append(f"{label} 没有列出要改的文件")

        task.files = [_normalize(p) for p in task.files]
        task.new_files = [_normalize(p) for p in task.new_files]
        fixed: list[str] = []
        for path in task.files:
            problem = _path_problem(path)
            if problem:
                problems.append(f"{label}: {problem}")
            elif path in tracked or path in created:
                fixed.append(path)
            elif path.lower() in by_lower:
                fixed.append(by_lower[path.lower()])  # 只是大小写不同
            elif (repo / path).exists():
                problems.append(f"{label}: {path} 没有纳入 git，隔离目录里不会有它")
            else:
                problems.append(f"{label}: 要修改的 {path} 不存在，新建请写进 new_files")
        if len(fixed) == len(task.files):
            task.files = fixed
        for path in task.new_files:
            problem = _path_problem(path)
            if problem:
                problems.append(f"{label}: {problem}")
            elif path.lower() in by_lower or path in created:
                problems.append(f"{label}: {path} 已经存在，请写进 files")
            elif gitops.is_ignored(repo, path):
                problems.append(f"{label}: {path} 被 .gitignore 忽略，提交时会丢失")
        created.update(task.new_files)
        task.assignee = task.assignee.strip()
        if task.assignee and team is not None and task.assignee not in team:
            problems.append(f"{label} 分给了不存在的电脑: {task.assignee}")
        if task.assignee:
            for path in task.files + task.new_files:
                reason = patch.risky_path(path)
                if reason:
                    problems.append(f"{label}: {path} {reason}，请把这个任务留给本机")
        unknown = [c for c in task.counterexamples if c not in valid_ids]
        if unknown:
            problems.append(f"{label} 引用了不存在或未成立的反例: {', '.join(unknown)}")

    covered = {c for task in plan.tasks for c in task.counterexamples}
    skipped = {s.id for s in plan.skipped_counterexamples if s.reason.strip()}
    missing = sorted(valid_ids - covered - skipped)
    if missing:
        problems.append(f"这些成立的反例没有归到任务，也没说明为什么不处理: {', '.join(missing)}")
    return problems


def _split_prompt(data: dict[str, Any], team: dict[str, Any]) -> str:
    latest: dict[str, Speech] = {}
    for item in data["history"]:
        if isinstance(item, Speech):
            latest[item.role] = item
    judgment: Judgment = data["judgment"]
    speeches = "\n\n".join(
        render_speech(latest[role], n)
        for n, role in enumerate(("architect", "implementer", "tester"), start=1)
        if role in latest
    )
    decisions = "\n".join(
        f"- {d.issue}\n  结论: {d.decision}\n  理由: {d.reason}" for d in judgment.decisions
    )
    ces = "\n".join(
        f"- [{c['id']}] {c['scenario']} / 会导致: {c['failure']}"
        for c in data["counterexamples"]
    )
    return "\n".join(
        [
            "# 需求", data["requirement"], "",
            "# 最终方案", judgment.final_approach, "",
            "# 决策", decisions or "（无）", "",
            "# 已知最大弱点", judgment.biggest_weakness or "（无）", "",
            "# 各角色最终意见（与决策冲突时以决策为准）", speeches or "（无）", "",
            "# 成立的反例", ces or "（无）",
            *(["", "# 可以分派的成员", describe_team(team)] if team else []),
        ]
    )


def describe_team(team: dict[str, Any]) -> str:
    return "\n".join(
        f"- {name}：" + (
            f"在自己电脑上有仓库，能跑测试（{agent['note']}）" if "task" in agent["kinds"]
            else "只能看到发去的文件，不能跑测试"
        )
        for name, agent in team.items()
    )


def usable_team(team: dict[str, Any], repo: Path, remote: str) -> dict[str, Any]:
    """能替这个仓库写代码的成员。工位要登记了同一个远端仓库才算。"""
    mine = ""
    if remote:
        mine = remote_id(gitops.repo_root(repo)[0], remote)
    return {
        name: agent for name, agent in team.items()
        if "code" in agent["kinds"] or ("task" in agent["kinds"] and mine and agent["repo"] == mine)
    }


async def split_session(
    session: Path,
    *,
    models: dict[str, ModelSpec],
    roles: dict[str, str],
    checks: list[str],
    setup: list[str],
    usage: Usage,
    team: dict[str, Any] | None = None,
    remote: str = "",
) -> Path:
    """让模型拆任务，程序校验后写出 tasks.json / tasks.md。"""
    if (session / EXEC_STATE_FILE).is_file():
        raise ExecuteError("这个会话已经开始执行，不能重新拆任务；请用新的讨论会话")
    data = load_session(session)
    repo: Path = data["repo"]
    if not repo.is_dir():
        raise ExecuteError(f"会话记录的仓库不存在: {repo}")
    gitops.repo_root(repo)
    gitops.head(repo)

    spec = models[roles["splitter"]]
    valid_ids = {c["id"] for c in data["counterexamples"]}
    progress.start(session, "split", _headline(data["requirement"]))
    progress.current.stage("拆任务")
    team = usable_team(team or {}, repo, remote)
    base_prompt = _split_prompt(data, team)
    prompt, plan, problems = base_prompt, TaskPlan(), []
    for attempt in range(2):
        console.print(f"  拆任务（{spec.alias}，第 {attempt + 1} 次）")
        usage.add(SYSTEM["splitter"], prompt)
        step = progress.current.begin("splitter", spec.alias)
        try:
            plan = await complete_json(spec, SYSTEM["splitter"], prompt, TaskPlan, cwd=repo)
        except LLMError as exc:
            progress.current.finish("failed", str(exc))
            raise
        progress.current.end(step)
        problems = validate_plan(plan, repo, valid_ids, team)
        if not problems:
            break
        for problem in problems:
            console.print(f"  [yellow]- {problem}[/yellow]")
        prompt = (
            f"{base_prompt}\n\n# 上一次的结果\n{plan.model_dump_json(indent=1)}\n\n"
            "# 必须修正的问题\n" + "\n".join(f"- {p}" for p in problems)
        )
    if problems:
        progress.current.finish("failed", "任务清单两次都不合格")
        raise ExecuteError("任务清单两次都不合格，没有写出文件：\n- " + "\n- ".join(problems))

    payload = {
        "version": 1,
        "title": _headline(data["requirement"]),
        "repo": str(repo),
        "setup": setup,
        "checks": checks,
        "remote": remote if any("task" in a["kinds"] for a in team.values()) else "",
        "questions": [{"q": q, "a": ""} for q in data["judgment"].open_questions],
        "tasks": [t.model_dump() for t in plan.tasks],
        "skipped_counterexamples": [s.model_dump() for s in plan.skipped_counterexamples],
    }
    _write_json(session / TASKS_FILE, payload)
    (session / APPROVAL_FILE).unlink(missing_ok=True)
    write_tasks_md(session, payload)
    progress.current.finish("attention", "任务清单拆好了，等你确认")
    return session / TASKS_MD


def write_tasks_md(session: Path, payload: dict[str, Any]) -> None:
    def code_list(items: list[str]) -> str:
        return "\n".join(f"- `{item}`" for item in items) or "- （无）"

    known = {
        c["id"]: f"{c['scenario']} → {c['failure']}"
        for c in load_session(session)["counterexamples"]
    }
    parts = [
        f"# 任务清单：{payload['title']}",
        f"仓库：`{payload['repo']}`",
        "## 准备命令",
        code_list(payload["setup"]),
        "## 检查命令",
        code_list(payload["checks"]),
        *(["## 会推送到", f"远端 `{payload['remote']}` 的 `aidiscuss/` 分支。能读这个远端的人都看得到。"]
          if payload.get("remote") else []),
        "## 需要你回答",
        "\n".join(
            f"{n}. {item['q']}" + (f"\n   - 回答：{item['a']}" if item["a"] else "")
            for n, item in enumerate(payload["questions"], start=1)
        )
        or "（无）",
        "## 任务",
    ]
    for raw in payload["tasks"]:
        task = Task(**raw)
        extra = f"\n\n由谁做：{task.assignee or '本机'}"
        if task.depends_on:
            extra += f"\n\n依赖：{', '.join(task.depends_on)}"
        if task.counterexamples:
            extra += "\n\n要防住的反例：\n" + "\n".join(
                f"- {i}：{known.get(i, '')}" for i in task.counterexamples
            )
        parts.append(render_task(task, prefix="### ") + extra)
    if payload["skipped_counterexamples"]:
        parts.append("## 不处理的反例")
        parts.append(
            "\n".join(
                f"- {s['id']}：{known.get(s['id'], '')}\n  - 理由：{s['reason']}"
                for s in payload["skipped_counterexamples"]
            )
        )
    (session / TASKS_MD).write_text("\n\n".join(parts) + "\n", encoding="utf-8")


# ---------------------------------------------------------------- 确认


def call_range(count: int, reviewers: int = 1) -> tuple[int, int]:
    """预计模型调用次数：每个任务写一次、每家验收一次，加上返工和总验收。"""
    final = reviewers if count > 1 else 0
    each = 1 + reviewers
    return each * count + final, each * (MAX_REWORK + 1) * count + final


def merge_reviews(reports: list[tuple[str, ReviewReport]], ce_ids: list[str]) -> ReviewReport:
    """把几家的验收合成一份：谁提出的硬伤都算，反例只要有一家说没防住就算没防住。"""
    if len(reports) == 1:
        return reports[0][1]
    merged = ReviewReport(
        summary="；".join(f"{name}：{r.summary}" for name, r in reports if r.summary))
    for name, report in reports:
        for issue in report.issues:
            merged.issues.append(issue.model_copy(update={"text": f"[{name}] {issue.text}"}))
    for ce in ce_ids:
        said = [(name, c) for name, r in reports for c in r.counterexamples if c.id == ce]
        if not said:
            continue
        name, check = next(((n, c) for n, c in said if not c.covered), said[0])
        merged.counterexamples.append(
            check.model_copy(update={"reason": f"[{name}] {check.reason}"}))
    return merged


def approve_session(
    session: Path, *, ask: Callable[[str], str] | None, by: str = "终端输入"
) -> bool:
    """逐个回答未决问题，再确认。ask 负责取得用户输入；None 表示用户预先设了自动确认。"""
    if ask is None:
        if not settings.enabled("approve"):
            raise ExecuteError("没有打开自动确认")
        by, ask = "无人值守设置", lambda text: "yes" if "输入 yes" in text else ""
    path = session / TASKS_FILE
    if not path.is_file():
        raise ExecuteError(f"没有 {TASKS_FILE}，请先运行 split")
    if (session / EXEC_STATE_FILE).is_file():
        raise ExecuteError("已经开始执行，不能再改确认")
    payload = _read_json(path)
    # 用户可能手工改过清单，重新校验
    plan = TaskPlan(
        tasks=payload["tasks"],
        skipped_counterexamples=payload["skipped_counterexamples"],
    )
    repo = Path(payload["repo"])
    valid_ids = {c["id"] for c in load_session(session)["counterexamples"]}
    problems = validate_plan(plan, repo, valid_ids)
    if problems:
        raise ExecuteError("任务清单有问题：\n- " + "\n- ".join(problems))
    payload["tasks"] = [t.model_dump() for t in plan.tasks]

    for item in payload["questions"]:
        if not item["a"]:
            answer = ask(f"{item['q']}\n  你的回答（直接回车 = {DEFAULT_ANSWER}）: ")
            item["a"] = answer.strip() or DEFAULT_ANSWER

    if ask("输入 yes 确认按这份清单执行: ").strip().lower() != "yes":
        return False
    _write_json(path, payload)
    write_tasks_md(session, payload)
    _write_json(
        session / APPROVAL_FILE,
        {
            "tasks_sha256": _sha256(path),
            "base": gitops.head(repo),
            "by": by,
            "at": datetime.now().isoformat(timespec="seconds"),
        },
    )
    return True


def assign_all(session: Path, name: str) -> None:
    """把整份清单交给同一个成员。清单变了，要重新确认。"""
    path = session / TASKS_FILE
    if not path.is_file():
        raise ExecuteError(f"没有 {TASKS_FILE}，请先运行 split")
    payload = _read_json(path)
    if all(t.get("assignee") == name for t in payload["tasks"]):
        return
    if (session / EXEC_STATE_FILE).is_file():
        raise ExecuteError("已经开始执行，不能再换人")
    for task in payload["tasks"]:
        task["assignee"] = name
    _write_json(path, payload)
    write_tasks_md(session, payload)
    raise ExecuteError(f"已把全部任务改为由 {name} 完成，请重新运行 approve 确认，再运行 execute")


# ---------------------------------------------------------------- 执行


@contextmanager
def _session_lock(session: Path) -> Iterator[None]:
    """同一会话只允许一个 execute；进程退出时系统自动释放。"""
    handle = (session / "execute.lock").open("a+b")
    try:
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ExecuteError("这个会话正在被另一个 execute 执行") from exc
        yield
    finally:
        handle.close()


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        import locale

        return data.decode(locale.getpreferredencoding(False), errors="replace")


def _timeout(key: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(key, "") or default))
    except ValueError:
        return default


def run_commands(commands: list[str], cwd: Path, repo: Path) -> tuple[bool, str]:
    """依次运行用户给的命令，遇到失败就停。返回 (是否全过, 输出)。

    命令里的 {repo} 会换成原仓库路径，方便引用没有纳入 git 的虚拟环境等。
    """
    timeout = _timeout("AIDISCUSS_CHECK_TIMEOUT", 900)
    logs: list[str] = []
    for command in commands:
        actual = command.replace("{repo}", str(repo))
        try:
            code, out, err = run_process(actual, cwd=cwd, timeout=timeout, shell=True)
            text = (_decode(out) + "\n" + _decode(err)).strip()
        except subprocess.TimeoutExpired:
            code, text = -1, f"超过 {timeout} 秒没有结束，已终止"
        if len(text) > OUTPUT_TAIL:
            text = "…（只保留末尾）\n" + text[-OUTPUT_TAIL:]
        logs.append(f"$ {actual}\n{text}\n[退出码 {code}]")
        if code != 0:
            return False, "\n\n".join(logs)
    return True, "\n\n".join(logs) or "（没有配置检查命令）"


def _overlap(first: set[str], second: set[str]) -> bool:
    """两组路径会不会互相影响：同一个文件，或者一个要建文件、另一个把它当目录。"""
    return any(
        a == b or a.startswith(b + "/") or b.startswith(a + "/")
        for a in (x.lower() for x in first) for b in (x.lower() for x in second)
    )


def _worktree_location(root: Path, session: Path, *, shared: bool = False) -> tuple[Path, str]:
    """决定 worktree 目录和分支名，避开已存在的。要推送的加随机后缀，免得和别人的重名。"""
    match = re.match(r"\d{8}-\d{6}", session.name)
    slug = match.group(0) if match else re.sub(r"[^A-Za-z0-9]+", "-", session.name).strip("-")
    slug = slug[:32] or "session"
    if shared:
        slug += "-" + secrets.token_hex(2)
    configured = os.environ.get("AIDISCUSS_WORKTREE_ROOT", "").strip()
    base = Path(configured).expanduser() if configured else root.parent / ".aidiscuss-wt"
    suffix = 1
    while True:
        name = slug if suffix == 1 else f"{slug}-{suffix}"
        path, branch = base / f"{root.name}-{name}", f"aidiscuss/{name}"
        if not path.exists() and not gitops.branch_exists(root, branch):
            return path, branch
        suffix += 1


class Executor:
    def __init__(
        self,
        session: Path,
        models: dict[str, ModelSpec],
        roles: dict[str, str],
        usage: Usage,
        team: dict[str, Any] | None = None,
        client: RoomClient | None = None,
        confirm: Callable[[str, str], bool] | None = None,
        options: dict[str, bool] | None = None,
    ) -> None:
        self.session = session
        self.options = settings.load() if options is None else options
        self.team = team or {}
        self.client = client
        self.confirm = confirm  # 让人看完改动后决定能不能运行；None 表示现在没有人
        self.lock = asyncio.Lock()       # 隔离目录一次只给一个任务用
        self.push_lock = asyncio.Lock()
        self.coder = models[roles["coder"]]
        self.reviewers = [models[a] for a in aliases_of(roles["reviewer"])]
        self.usage = usage
        self.payload = _read_json(session / TASKS_FILE)
        self.tasks = [Task(**raw) for raw in self.payload["tasks"]]
        self.repo = Path(self.payload["repo"])
        self.root, self.prefix = gitops.repo_root(self.repo)
        data = load_session(session)
        self.requirement: str = data["requirement"]
        self.judgment: Judgment = data["judgment"]
        self.counterexamples = {c["id"]: c for c in data["counterexamples"]}
        self.state: dict[str, Any] = {}
        self.repo_changed = False
        self.shared = any(t.assignee for t in self.tasks)  # 有任务分给别人
        (session / LOG_DIR).mkdir(exist_ok=True)

    # ---- 状态 ----

    @property
    def worktree(self) -> Path:
        return Path(self.state["worktree"])

    @property
    def workdir(self) -> Path:
        """agent 和检查命令的工作目录：对应用户给的 --repo（可能是子目录）。"""
        return self.worktree / self.prefix if self.prefix else self.worktree

    def save(self) -> None:
        _write_json(self.session / EXEC_STATE_FILE, self.state)

    def log(self, name: str, text: str) -> None:
        (self.session / LOG_DIR / name).write_text(text, encoding="utf-8")

    def allowed(self, task: Task) -> set[str]:
        return {self.prefix + path for path in task.files + task.new_files}

    def changed(self, task: Task | None = None) -> set[str]:
        """本任务造成的改动：去掉准备命令和检查命令留下的文件。"""
        noise = set(self.state["noise"])
        if task is not None:
            noise -= self.allowed(task)
        return gitops.changed_files(self.worktree) - noise

    # ---- 开始 / 续跑 ----

    def check_approval(self) -> dict[str, Any]:
        path = self.session / APPROVAL_FILE
        if not path.is_file():
            raise ExecuteError("还没有确认任务清单，请先运行 approve")
        approval = _read_json(path)
        if approval["tasks_sha256"] != _sha256(self.session / TASKS_FILE):
            raise ExecuteError("确认之后任务清单又被改过，请重新运行 approve")
        return approval

    def start(self, approval: dict[str, Any]) -> None:
        targets = set().union(*(self.allowed(task) for task in self.tasks))
        dirty = sorted(gitops.changed_files(self.root) & targets)
        if dirty:
            raise ExecuteError(
                "这些要改的文件有未提交的改动，隔离目录看不到它们，请先提交或存起来：\n- "
                + "\n- ".join(dirty)
            )
        worktree, branch = _worktree_location(self.root, self.session, shared=self.shared)
        if worktree.resolve().is_relative_to(Path(tempfile.gettempdir()).resolve()):
            console.print(
                "  [yellow]隔离目录在系统临时目录里，部分 CLI 对临时目录不限制写入[/yellow]"
            )
        console.print(f"  隔离目录 {worktree}\n  分支 {branch}")
        gitops.add_worktree(self.root, worktree, branch, approval["base"])
        self.state = {
            "worktree": str(worktree),
            "branch": branch,
            "base": approval["base"],
            "head": approval["base"],
            "tasks_sha256": approval["tasks_sha256"],
            "prepared": False,
            "noise": [],
            "status": "running",
            "tasks": {t.id: {"status": "pending", "attempts": 0} for t in self.tasks},
            "final_review": None,
        }
        self.save()

    def resume(self, approval: dict[str, Any]) -> None:
        self.state = _read_json(self.session / EXEC_STATE_FILE)
        if self.state["tasks_sha256"] != approval["tasks_sha256"]:
            raise ExecuteError("任务清单和已经开始的执行对不上")
        if not self.worktree.is_dir():
            raise ExecuteError(f"隔离目录不见了: {self.worktree}")
        self.check_branch()
        self.adopt_commit()
        if gitops.head(self.worktree) != self.state["head"]:
            raise ExecuteError(
                f"分支 {self.state['branch']} 上有不是由 execute 产生的提交，"
                "为避免弄丢它们，不自动继续"
            )
        leftover = self.changed()
        if self.state["prepared"] and leftover:
            # 改动留在原处，由 run_task 先检查再决定怎么接着做；这里只多存一份底
            stamp = datetime.now().strftime("%H%M%S")
            gitops.stage(self.worktree, leftover)
            patch = gitops.staged_diff(self.worktree, binary=True)
            self.log(f"leftover-{stamp}.patch", patch)
            console.print(f"  上次没提交的改动已备份为 {LOG_DIR}/leftover-{stamp}.patch")
            if self.shared:
                holder = next((t for t in self.tasks if t.id == self.state.get("holder")), None)
                if holder and self.local(holder):
                    self.stash(holder)
                gitops.discard(self.worktree, self.changed())
        self.state["status"] = "running"
        self.save()

    def adopt_commit(self) -> None:
        """上次刚提交完、还没记下来就断了：认出是自己的提交，接着用。"""
        name = self.state.get("committing")
        head = gitops.head(self.worktree)
        if not name or head == self.state["head"]:
            return
        parent = gitops.git(self.worktree, "rev-parse", "HEAD^", check=False).strip()
        if parent == self.state["head"]:
            info = self.state["tasks"][name]
            info.update(status="done", commit=head, problems=[])
            info.pop("ready", None)
            self.state.update(head=head, committing="")

    def check_branch(self) -> None:
        if gitops.current_branch(self.worktree) != self.state["branch"]:
            raise ExecuteError(f"{self.worktree} 被切到了别的分支，请先切回 {self.state['branch']}")

    async def prepare(self) -> None:
        """准备环境，并确认检查命令在改动之前就能通过。"""
        if self.state["prepared"]:
            return
        for label, commands in (
            ("准备命令", self.payload["setup"]),
            ("检查命令（改动前）", self.payload["checks"]),
        ):
            if not commands:
                continue
            console.print(f"  运行{label}")
            ok, output = await run_blocking(
                run_commands, commands, self.workdir, self.repo
            )
            self.log("setup.txt" if label == "准备命令" else "baseline.txt", output)
            if not ok:
                raise ExecuteError(
                    f"{label}失败，还没有开始改代码。解决后重新运行 execute。\n"
                    f"没纳入 git 的依赖可以用 --setup 准备，或在命令里用 {{repo}} 指向原仓库。\n\n{output}"
                )
        self.state["noise"] = sorted(gitops.changed_files(self.worktree))
        self.state["prepared"] = True
        self.save()

    # ---- 单个任务 ----

    def background(self) -> str:
        answers = "\n".join(
            f"- {item['q']}\n  答: {item['a']}" for item in self.payload["questions"]
        )
        return "\n".join(
            [
                "# 整体需求（背景，只做下面指定的任务）", self.requirement, "",
                "# 已确认的方案", self.judgment.final_approach, "",
                "# 用户对未决问题的回答", answers or "（无）",
            ]
        )

    def ce_text(self, ids: list[str]) -> str:
        return "\n".join(
            f"- [{i}] {self.counterexamples[i]['scenario']} / 会导致: "
            f"{self.counterexamples[i]['failure']}"
            for i in ids
            if i in self.counterexamples
        ) or "（无）"

    async def implement(self, task: Task, feedback: list[str]) -> str:
        prompt = "\n".join(
            [
                self.background(), "",
                "# 你的任务", render_task(task), "",
                "# 必须防住的反例", self.ce_text(task.counterexamples),
            ]
        )
        if feedback:
            prompt += (
                "\n\n# 返工\n你上一次的改动还在当前目录里，请在它的基础上修正这些问题：\n"
                + "\n".join(f"- {item}" for item in feedback)
            )
        if not self.coder.can_write:
            raise ExecuteError(f"{self.coder.alias} 不能直接在目录里写代码")
        self.usage.add(SYSTEM["coder"], prompt)
        return await complete(
            self.coder, SYSTEM["coder"], prompt, cwd=self.workdir, write=True
        )

    def changed_file_text(self) -> str:
        """联机成员读不到隔离目录，把改动过的文件全文附上（带行号，方便引用位置）。"""
        parts = ["# 改动后的文件全文（你读不到仓库，以这里为准）"]
        room = REMOTE_FILES_LIMIT
        names = self.changed() | gitops.files_between(
            self.worktree, self.state["base"], "HEAD"
        )
        for name in sorted(names):
            path = self.worktree / name
            if not name.startswith(self.prefix) or not path.is_file():
                continue
            text = _decode(path.read_bytes())
            numbered = "\n".join(f"{i}: {t}" for i, t in enumerate(text.splitlines(), 1))
            if "\0" in text or len(numbered) > room:
                parts.append(f"## {name[len(self.prefix):]}\n{OMITTED}")
                continue
            room -= len(numbered)
            parts.append(f"## {name[len(self.prefix):]}\n{numbered}")
        return "\n\n".join(parts)

    def writer_families(self, tasks: list[Task]) -> set[str]:
        """这些任务的代码是哪几家写的。"""
        names = [self.assignee(task) for task in tasks]
        return {self.coder.family if not name else (self.team.get(name) or {}).get("family", "")
                for name in names}

    def reviewers_for(self, tasks: list[Task]) -> list[ModelSpec]:
        """写代码的那家不验收自己的代码；只有一家可用时没得选。"""
        wrote = self.writer_families(tasks)
        return [r for r in self.reviewers if r.family not in wrote] or self.reviewers

    async def review(
        self, scope: str, diff: str, checks: str, ce_ids: list[str], tasks: list[Task]
    ) -> tuple[ReviewReport, list[str]]:
        """几家同时验收，再合并。返回 (验收报告, 必须修正的问题)。"""
        reviewers = self.reviewers_for(tasks)
        results = await asyncio.gather(
            *(self._review_one(r, scope, diff, checks, ce_ids) for r in reviewers),
            return_exceptions=True,
        )
        reports: list[tuple[str, ReviewReport]] = []
        failed: list[tuple[str, BaseException]] = []
        for reviewer, result in zip(reviewers, results):
            if isinstance(result, BaseException):
                failed.append((reviewer.alias, result))
            else:
                reports.append((reviewer.alias, result))
        for _, exc in failed:  # 只容忍模型自己出错，而且至少要有一家验收过
            if not reports or not isinstance(exc, (LLMError, ValueError)):
                raise exc
        report = merge_reviews(reports, ce_ids)
        for alias, exc in failed:
            console.print(f"  {alias} 没能验收：{exc}", style="yellow", markup=False)
            report.issues.append(ReviewIssue(
                text=f"{alias} 这次没能验收，结论只来自 {'、'.join(n for n, _ in reports)}",
                severity="minor"))
        blocking = [f"{i.text}（{', '.join(i.evidence)}）"
                    for i in report.issues if i.severity == "blocking"]
        answered = {c.id: c for c in report.counterexamples}
        for ce in ce_ids:
            check = answered.get(ce)
            if check is None:
                blocking.append(f"反例 {ce} 没有得到验收结论，请确认已经防住")
            elif not check.covered:
                blocking.append(f"反例 {ce} 没有防住：{check.reason}")
        report.verdict = "changes" if blocking else "pass"
        return report, blocking

    async def _review_one(
        self, reviewer: ModelSpec, scope: str, diff: str, checks: str, ce_ids: list[str]
    ) -> ReviewReport:
        """一家的验收。没有有效依据的问题降为参考。"""
        partial = len(diff) > DIFF_LIMIT and reviewer.is_remote
        if len(diff) > DIFF_LIMIT:
            diff = diff[:DIFF_LIMIT] + "\n…（diff 过长已截断，请直接阅读当前目录里的文件）"
        prompt = "\n".join(
            [
                self.background(), "",
                "# 验收对象", scope, "",
                "# 必须防住的反例", self.ce_text(ce_ids), "",
                "# 检查命令的输出", checks, "",
                "# diff", diff,
            ]
        )
        if reviewer.is_remote:
            files = self.changed_file_text()
            partial = partial or OMITTED in files
            prompt += "\n\n" + files
        self.usage.add(SYSTEM["reviewer"], prompt)
        step = progress.current.begin("验收", reviewer.alias)
        try:
            report = await complete_json(
                reviewer, SYSTEM["reviewer"], prompt, ReviewReport, cwd=self.workdir
            )
        except BaseException as exc:
            progress.current.end(step, ok=False, note=str(exc))
            raise
        for issue in report.issues:
            issue.evidence = validate_evidence(self.workdir, issue.evidence)
            # 材料没给全时，引用不到位置不是验收者的错
            if issue.severity == "blocking" and not issue.evidence and not partial:
                issue.severity = "minor"
                issue.text += "（没有给出有效的代码位置，降为参考）"
        bad = [i.text for i in report.issues if i.severity == "blocking"]
        bad += [f"反例 {c.id} 没有防住" for c in report.counterexamples
                if c.id in ce_ids and not c.covered]
        progress.current.end(step, not bad, bad[0] if bad else report.summary)
        return report

    async def attempt(self, task: Task, number: int, feedback: list[str]) -> list[str]:
        """实现一次并检查；返回问题列表，空表示已通过并提交。"""
        info = self.state["tasks"][task.id]
        console.print(f"  [dim]{task.id} 第 {number} 次实现（{self.coder.alias}）[/dim]")
        step = progress.current.begin(f"写代码（第 {number} 次）", self.coder.alias)
        summary = await self.implement(task, feedback)
        progress.current.end(step, note=summary)
        self.log(f"{task.id}-{number}.coder.txt", summary)
        info["summary"] = summary.strip()[-1500:]
        self.check_branch()
        if gitops.undo_agent_commits(self.worktree, self.state["head"]):
            console.print("  [yellow]实现者自己做了提交，已退回为未提交的改动[/yellow]")
        self.remove_scratch(task, number)
        return await self.evaluate(task, str(number))

    def remove_scratch(self, task: Task, number: int) -> None:
        """清掉实现者多建的文件，为这点事返工一次不划算；真有用的话检查会失败。"""
        extra = (self.changed(task) - self.allowed(task)) & gitops.new_files(self.worktree)
        if not extra:
            return
        gitops.stage(self.worktree, extra)
        self.log(f"{task.id}-{number}.extra.patch", gitops.staged_diff(self.worktree, binary=True))
        gitops.discard(self.worktree, extra)
        self.state["tasks"][task.id].setdefault("removed", []).extend(sorted(extra))
        console.print(f"  已移除清单外的新文件: {', '.join(sorted(extra))}", markup=False)

    async def evaluate(self, task: Task, label: str) -> list[str]:
        """对隔离目录里现有的改动做范围检查、跑检查命令、验收，通过就提交。"""
        tag = f"{task.id}-{label}"
        info = self.state["tasks"][task.id]
        info.pop("checks", None)  # 上一次的结论不能留到这一次的结果里
        info.pop("review", None)
        changed, allowed = self.changed(task), self.allowed(task)
        if not changed:
            return ["没有产生任何改动"]
        outside = sorted(changed - allowed)
        if outside:
            return [f"改了不允许改的文件，请恢复原样: {', '.join(outside)}"]

        if not self.local(task):
            self.show_code(task)
        step = progress.current.begin("运行检查命令")
        ok, checks = await run_blocking(
            run_commands, self.payload["checks"], self.workdir, self.repo
        )
        progress.current.end(step, ok)
        # 检查命令新产生的文件不算实现者的改动
        self.state["noise"] = sorted(
            set(self.state["noise"]) | (self.changed(task) - changed - allowed)
        )
        self.log(f"{tag}.checks.txt", checks)
        info["checks"] = "通过" if ok else "失败"
        if not ok:
            return [f"检查命令没有通过：\n{checks}"]

        gitops.stage(self.worktree, self.changed(task))
        diff = gitops.staged_diff(self.workdir)
        self.log(f"{tag}.diff", diff)
        names = "、".join(r.alias for r in self.reviewers_for([task]))
        console.print(f"  [dim]{task.id} 验收（{names}）[/dim]")
        report, blocking = await self.review(
            render_task(task), diff, checks, task.counterexamples, [task]
        )
        self.log(f"{tag}.review.json", report.model_dump_json(indent=2))
        info["review"] = report.model_dump()
        if blocking:
            return blocking
        self.state["committing"] = task.id
        self.save()
        try:
            info["commit"] = gitops.commit(self.worktree, f"{task.id} {task.title}".strip())
        except GitError as exc:
            return [f"提交没有成功，可能是仓库的提交钩子拦下的：{exc}"]
        self.state.update(head=info["commit"], committing="")
        return []

    async def run_task(self, task: Task) -> bool:
        info = self.state["tasks"][task.id]
        who = self.assignee(task)
        console.rule(f"[bold cyan]{task.id} {task.title}" + (f"（{who}）" if who else ""))
        progress.current.stage(f"{task.id} {task.title}")
        if not self.local(task) or not self.coder.can_write:
            done = await self.run_delivered(task)
            if done is not None:
                return done
        async with self.lock:
            self.state["holder"] = task.id
            self.restore(task)
            done = await self.run_local(task)
            if not done and self.shared:  # 隔离目录要让给别的任务
                self.stash(task)
                gitops.discard(self.worktree, self.changed(task))
            return done

    async def run_local(self, task: Task) -> bool:
        info = self.state["tasks"][task.id]
        previous = info["status"]
        continuing = previous != "pending" and bool(self.changed(task))
        problems: list[str] = []
        info.update(status="running")
        self.save()
        if continuing:
            # 上次可能只差一点，用户也可能已经在隔离目录里改好了，所以先验一次再说
            if previous == "running":
                self.remove_scratch(task, info["attempts"])
            console.print(f"  [dim]{task.id} 先检查现有改动[/dim]")
            label = f"recheck-{datetime.now().strftime('%H%M%S')}"
            problems = await self.evaluate(task, label)
            if not problems:
                return self.finish(task, [])
        for _ in range(MAX_REWORK + 1):
            info["attempts"] += 1
            problems = await self.attempt(task, info["attempts"], problems)
            if not problems:
                return self.finish(task, [])
            info["problems"] = problems
            self.save()
            for problem in problems:
                console.print("  - " + problem.splitlines()[0][:200], style="yellow", markup=False)
        return self.finish(task, problems)

    # ---- 别人做的任务（以及只会输出文件的本机模型） ----

    def assignee(self, task: Task) -> str:
        return self.state["tasks"][task.id].get("assignee", task.assignee)

    def local(self, task: Task) -> bool:
        return not self.assignee(task)

    def _changes_file(self, task: Task) -> Path:
        return self.session / LOG_DIR / f"{task.id}.changes.json"

    def load_changes(self, task: Task) -> Changes:
        path = self._changes_file(task)
        return patch.load(_read_json(path)) if path.is_file() else {}

    def stash(self, task: Task) -> None:
        """把隔离目录里这个任务的改动存起来，下次接着用。"""
        found: Changes = {}
        for name in self.changed(task) & self.allowed(task):
            path = self.worktree / name
            found[name] = path.read_bytes() if path.is_file() else None
        _write_json(self._changes_file(task), patch.dump(found))

    def restore(self, task: Task) -> None:
        if self.shared and not self.changed(task):
            patch.apply(self.load_changes(task), self.worktree)

    def show_code(self, task: Task) -> None:
        """检查命令会在这台电脑上执行别人写的代码，先让人看过，或由用户预先设为自动。"""
        info = self.state["tasks"][task.id]
        gitops.stage(self.worktree, self.changed(task))
        diff = gitops.staged_diff(self.worktree)
        digest = hashlib.sha256(diff.encode()).hexdigest()
        name = f"{task.id}.review-me.diff"
        self.log(name, diff)
        approvals = self.session / CODE_APPROVALS
        if info.get("approved") == digest or self.options.get("remote_code"):
            return
        if approvals.is_file() and _read_json(approvals).get(task.id) == digest:
            info["approved"] = digest
            return
        info["pending"] = {"sha256": digest, "file": name}
        if self.confirm is None:
            raise NeedsHuman
        title = f"{task.id} {task.title}，由 {self.assignee(task)} 完成"
        if not self.confirm(title, diff):
            raise Refused("你看过改动后不同意运行")
        info["approved"] = digest

    async def run_delivered(self, task: Task) -> bool | None:
        """改动由别处交来：取得 -> 写入隔离目录 -> 检查和验收。返回 None 表示改由本机写代码。"""
        info = self.state["tasks"][task.id]
        problems: list[str] = list(info.get("problems") or [])
        ready = info.get("ready", False)
        if info["status"] == "blocked":
            info["rounds"] = 0
        info["status"] = "running"
        self.save()
        while True:
            if not ready:
                if not info.get("job"):  # 有编号说明是接着等上一次的，不算新的一轮
                    if info.get("rounds", 0) > MAX_REWORK:
                        return self.give_up(task, problems)
                    info["rounds"] = info.get("rounds", 0) + 1
                    info["attempts"] += 1
                step = progress.current.begin(
                    f"写代码（第 {info['attempts']} 次）", self.assignee(task) or self.coder.alias)
                try:
                    changes, summary = await self.obtain(task, problems)
                except (LLMError, PatchError, GitError, RoomError) as exc:
                    progress.current.end(step, ok=False, note=str(exc))
                    info.pop("job", None)
                    problems = [str(exc)]
                    if isinstance(exc, PatchError):
                        continue
                    return self.give_up(task, problems)
                progress.current.end(step, note=summary)
                info["summary"] = summary.strip()[-1500:]
                _write_json(self._changes_file(task), patch.dump(changes))
            info["ready"] = True
            info.pop("job", None)
            self.save()
            async with self.lock:
                self.state["holder"] = task.id
                self.save()
                try:
                    problems = await self.land(task)
                except Refused as exc:
                    info.pop("ready", None)
                    return self.finish(task, [str(exc)])
                except NeedsHuman:
                    info["status"] = "waiting"  # ready 保留，下次直接从这里继续
                    self.save()
                    console.print(f"  [yellow]{task.id} 等你看过改动[/yellow]")
                    return False
                finally:
                    if gitops.head(self.worktree) == self.state["head"]:
                        gitops.discard(self.worktree, gitops.changed_files(self.worktree)
                                       - set(self.state["noise"]))
            ready = False
            info.pop("ready", None)
            if not problems:
                return self.finish(task, [])
            info["problems"] = problems
            self.save()
            for problem in problems:
                console.print("  - " + problem.splitlines()[0][:200], style="yellow", markup=False)

    async def land(self, task: Task) -> list[str]:
        """把取得的改动写进隔离目录，走和本机一样的检查。"""
        changes = self.load_changes(task)
        try:
            patch.check(changes, self.allowed(task), self.worktree, hooks_dir(self.worktree))
            patch.apply(changes, self.worktree)
            return await self.evaluate(task, str(self.state["tasks"][task.id]["attempts"]))
        except PatchError as exc:
            return [str(exc)]

    def give_up(self, task: Task, problems: list[str]) -> bool | None:
        """对方做不了：按设置改由本机接着做，否则停下等人。"""
        info = self.state["tasks"][task.id]
        if self.assignee(task) and self.options.get("fallback_local") and self.coder.ready:
            who = info.get("assignee", task.assignee)
            info.setdefault("notes", []).append(f"{who} 没能完成，改由本机完成：{problems[0][:200]}")
            info.update(assignee="", rounds=0)
            self._changes_file(task).unlink(missing_ok=True)
            self.save()
            console.print(f"  [yellow]{task.id} 改由本机完成[/yellow]")
            return None if self.coder.can_write else self.finish(task, problems)
        return self.finish(task, problems)

    async def obtain(self, task: Task, feedback: list[str]) -> tuple[Changes, str]:
        who = self.assignee(task)
        agent = self.team.get(who)
        if who and agent is None:
            raise LLMError(f"{who} 不在线，或没有共享")
        if agent and "task" in agent["kinds"]:
            return await self.obtain_from_workspace(task, who, agent, feedback)
        return await self.obtain_files(task, who, agent, feedback)

    async def obtain_files(
        self, task: Task, who: str, agent: dict[str, Any] | None, feedback: list[str]
    ) -> tuple[Changes, str]:
        """对方只看得到发去的文件，回传改好的完整文件。"""
        previous = self.load_changes(task)
        parts = [self.background(), "", "# 你的任务", render_task(task), "",
                 "# 必须防住的反例", self.ce_text(task.counterexamples), "", "# 文件现在的内容"]
        size = 0
        for path in task.files + task.new_files:
            name = self.prefix + path
            if name in previous:
                data = previous[name]
            else:
                try:
                    data = gitops.git_bytes(self.worktree, "cat-file", "blob", f"HEAD:{name}")
                except GitError:
                    data = None
            if data is None:
                parts.append(f"## {path}\n（现在不存在）")
                continue
            text = data.decode("utf-8", "replace")
            size += len(text)
            # 不是 UTF-8 的文件回传后编码会变
            if "\0" in text or "\ufffd" in text or size > REMOTE_FILES_LIMIT:
                raise LLMError("任务涉及的文件太大，或不是 UTF-8 文本，不能用回传文件的方式做")
            parts.append(f"## {path}\n<file>\n{text}\n</file>")
        if feedback:
            parts.append("# 返工\n上面已经包含你上一次的改动，请修正这些问题：\n"
                         + "\n".join(f"- {f}" for f in feedback))
        prompt, system = "\n".join(parts), SYSTEM["patcher"]
        self.usage.add(system, prompt)
        if agent is None:
            result = await complete_json(self.coder, system, prompt, CodePatch, cwd=self.workdir)
        else:
            text = await self.send(task, who, agent, "code", system, prompt)
            try:
                result = CodePatch.model_validate(extract_json(text))
            except (ValueError, LLMError) as exc:
                raise PatchError("回复不是要求的 JSON 格式") from exc
        # 不合格的不并进来，否则之后每一轮都带着它
        fresh = {self.prefix + p: d for p, d in patch.to_changes(result).items()}
        patch.check({p: d for p, d in fresh.items() if d is not None or p not in previous},
                    self.allowed(task), self.worktree, hooks_dir(self.worktree))
        merged = dict(previous)
        for name, data in fresh.items():
            exists = bool(gitops.git(self.worktree, "ls-tree", "HEAD", "--", name).strip())
            if data is None and not exists:
                merged.pop(name, None)
            else:
                merged[name] = data
        return merged, result.summary

    async def send(
        self, task: Task, who: str, agent: dict[str, Any], kind: str, system: str, text: str
    ) -> str:
        """请求编号先存盘再发，中断后用同一编号取结果，不让对方多跑一次。"""
        assert self.client
        info = self.state["tasks"][task.id]
        info["job"] = info.get("job") or secrets.token_hex(8)
        self.save()
        return await request(self.client, who, (agent["member"], agent["alias"]), kind, system, text,
                             role="写代码", job=info["job"], title=f"{task.id} {task.title}")

    async def obtain_from_workspace(
        self, task: Task, who: str, agent: dict[str, Any], feedback: list[str]
    ) -> tuple[Changes, str]:
        """对方在自己电脑上完成并推送分支，这里取回来。"""
        info, remote = self.state["tasks"][task.id], self.payload.get("remote", "")
        if not remote:
            raise LLMError("拆任务时没有指定共用的 git 远端")
        order = info.get("order")
        if not info.get("job"):  # 有编号说明上次派出去还没取到结果，沿用原来的内容
            async with self.push_lock:
                base = self.state["head"]
                await run_blocking(gitops.git, self.root, "push", "--quiet", remote,
                                   f"{base}:refs/heads/{self.state['branch']}")
            again = bool(order and info.get("delivered") and feedback)
            order = TaskOrder(
                task=task, background=self.background(),
                counterexamples=self.ce_text(task.counterexamples), feedback=feedback,
                base=order["base"] if again else base, base_branch=self.state["branch"],
                branch=order["branch"] if again
                else f"{self.state['branch']}-{task.id}-{secrets.token_hex(2)}",
                previous=info["delivered"] if again else "",
            ).model_dump()
            info["order"] = order
            info.pop("delivered", None)
            report = None
        else:
            report = await run_blocking(self.pushed_already, order, remote)
        if report is None:
            text = TaskOrder(**order).model_dump_json()
            self.usage.add("", text)
            reply = await self.send(task, who, agent, "task", "", text)
            try:
                report = TaskReport.model_validate_json(reply)
            except ValueError as exc:
                raise LLMError(f"{who} 的回复格式不对") from exc
        if not re.fullmatch(r"[0-9a-f]{40,64}", report.commit):
            raise LLMError(f"{who} 交回的提交号不对")
        ref = f"refs/remotes/{remote}/{order['branch']}"
        await run_blocking(gitops.git, self.root, "fetch", "--quiet", remote,
                           f"+refs/heads/{order['branch']}:{ref}")
        if gitops.git(self.root, "rev-parse", ref).strip() != report.commit:
            raise LLMError(f"{who} 推送的分支和交回的提交号对不上")
        changes = gitops.remote_changes(self.root, order["base"], report.commit)
        info["delivered"] = report.commit
        for name in changes:  # 派出之后这里又变过的文件，直接覆盖会弄丢别人的改动
            if gitops.git(self.root, "diff", "--name-only", order["base"], self.state["head"],
                          "--", name).strip():
                raise LLMError(f"{name} 在派出之后被别的任务改过")
        return changes, report.summary + f"\n\n那台电脑的检查输出：\n{report.checks[-800:]}"

    def pushed_already(self, order: dict[str, Any], remote: str) -> TaskReport | None:
        """上次中断时对方可能已经推送了，直接用，不再让对方跑一遍。"""
        line = gitops.git(self.root, "ls-remote", remote, f"refs/heads/{order['branch']}", check=False)
        commit = line.split("\t")[0].strip()
        if not commit or commit in (order["base"], order["previous"]):
            return None
        return TaskReport(commit=commit, summary="（上次中断前已经推送）")

    # ---- 安排顺序 ----

    async def run_tasks(self) -> None:
        """依赖做完、文件不重叠的任务同时进行。全部由本机做时，仍然一个接一个，失败就停。"""
        running: dict[str, asyncio.Task[bool]] = {}
        tried: set[str] = set()
        stopped = False
        by_id = {task.id: task for task in self.tasks}
        try:
            while True:
                for task in self.tasks:
                    if task.id in tried or self.state["tasks"][task.id]["status"] == "done":
                        continue
                    if any(self.state["tasks"][d]["status"] != "done" for d in task.depends_on):
                        continue
                    if any(_overlap(self.allowed(task), self.allowed(by_id[n])) for n in running):
                        continue
                    if not self.shared and (running or stopped):
                        break
                    tried.add(task.id)
                    running[task.id] = asyncio.create_task(self.run_task(task))
                if not running:
                    return
                await asyncio.wait(running.values(), return_when=asyncio.FIRST_COMPLETED)
                for name in [n for n, job in running.items() if job.done()]:
                    if not running.pop(name).result():
                        stopped = True
        except BaseException:
            for job in running.values():
                job.cancel()
            await asyncio.gather(*running.values(), return_exceptions=True)
            raise

    def finish(self, task: Task, problems: list[str]) -> bool:
        done = not problems
        self.state["tasks"][task.id].update(
            status="done" if done else "blocked", problems=problems
        )
        self.save()
        if done:
            console.print(f"  [green]{task.id} 通过[/green]")
        return done

    # ---- 总流程 ----

    async def final_review(self) -> bool:
        if len(self.tasks) < 2:  # 只有一个任务时和单任务验收是同一份 diff
            return True
        console.rule("[bold cyan]总验收")
        progress.current.stage("总验收")
        diff = gitops.git(
            self.workdir, "diff", "--no-ext-diff", "--no-color", "--relative",
            self.state["base"], "HEAD",
        )
        ids = [c for task in self.tasks for c in task.counterexamples]
        scope = "所有任务合在一起，重点看任务之间是否冲突、整体需求是否达到。\n\n" + "\n\n".join(
            render_task(task) for task in self.tasks
        )
        report, blocking = await self.review(
            scope, diff, "每个任务完成时检查命令都已通过", list(dict.fromkeys(ids)),
            self.tasks,
        )
        self.state["final_review"] = {**report.model_dump(), "problems": blocking}
        self.save()
        return not blocking

    async def run(self) -> str:
        approval = self.check_approval()
        progress.start(self.session, "execute", self.payload["title"])
        progress.current.stage("准备隔离目录")
        if (self.session / EXEC_STATE_FILE).is_file():
            console.rule("[bold cyan]继续上次的执行")
            self.resume(approval)
        else:
            console.rule("[bold cyan]准备隔离目录")
            self.start(approval)
        before = gitops.fingerprint(self.root)
        try:
            await self.prepare()
            await self.run_tasks()
            infos = self.state["tasks"].values()
            if all(info["status"] == "done" for info in infos):
                clean = await self.final_review()
                self.state["status"] = "done" if clean else "attention"
            elif any(info["status"] == "waiting" for info in infos):
                self.state["status"] = "waiting"
            else:
                self.state["status"] = "blocked"
        except BaseException:
            self.state["status"] = "interrupted"
            raise
        finally:
            try:
                self.repo_changed = gitops.fingerprint(self.root) != before
            except GitError:
                self.repo_changed = True
            self.save()
            self.write_result()
        return self.state["status"]

    # ---- 结果 ----

    def write_result(self) -> None:
        labels = {
            "done": "全部完成，可以由你检查后合并",
            "attention": "任务都完成了，但总验收提出了问题，合并前请先看",
            "blocked": "有任务返工后仍没通过，已停下，需要你处理",
            "waiting": "有其他电脑写的代码等你看过才能运行，见下面的说明",
            "interrupted": "中途停止，重新运行 execute 可以继续",
        }
        names = {"pending": "未开始", "running": "未完成", "done": "通过", "blocked": "需要人处理",
                 "waiting": "等你看改动"}
        state = self.state
        parts = [
            f"# 执行结果：{self.payload['title']}",
            f"**{labels.get(state['status'], state['status'])}**",
            "\n".join(
                [
                    f"- 仓库：`{self.repo}`",
                    f"- 隔离目录：`{state['worktree']}`",
                    f"- 分支：`{state['branch']}`，从 `{state['base'][:10]}` 开始",
                    f"- 写代码：{self.coder.alias}；验收：{'、'.join(r.alias for r in self.reviewers)}"
                    + ("；部分任务由其他电脑完成" if self.shared else "")
                    + ("（同一厂家，验收参考价值有限）"
                       if {r.family for r in self.reviewers} == {self.coder.family} else ""),
                    f"- 本次运行的模型调用：{self.usage.summary()}",
                ]
            ),
        ]
        if self.repo_changed:
            parts.append(
                "> 执行期间原仓库的状态有变化。execute 不会改它，请确认是不是你自己在改。"
            )
        parts.append("## 任务")
        for task in self.tasks:
            info = state["tasks"][task.id]
            lines = [f"### {task.id} {task.title}：{names[info['status']]}", ""]
            lines.append(f"- 由谁做：{info.get('assignee', task.assignee) or '本机'}")
            lines += [f"- {note}" for note in info.get("notes", [])]
            lines.append(f"- 实现次数：{info['attempts']}")
            if info["status"] == "waiting":
                lines.append(f"- 等你看的改动：`{self.session / LOG_DIR / info['pending']['file']}`")
            if info.get("checks"):
                lines.append(f"- 检查命令：{info['checks']}")
            if info.get("commit"):
                lines.append(f"- 提交：`{info['commit'][:10]}`")
            if info.get("removed"):
                lines.append(f"- 已移除清单外的新文件：{', '.join(info['removed'])}")
            for problem in info.get("problems") or []:
                lines.append(f"- 未解决：{problem}")
            review = info.get("review") or {}
            for check in review.get("counterexamples", []):
                mark = "已防住" if check["covered"] else "没防住"
                lines.append(f"- 反例 {check['id']}：{mark}。{check['reason']}")
            for issue in review.get("issues", []):
                if issue["severity"] == "minor":
                    lines.append(f"- 参考意见：{issue['text']}")
            if info.get("summary"):
                lines += ["", "实现者的说明（未经核实）：", "", f"> {info['summary']}".replace("\n", "\n> ")]
            parts.append("\n".join(lines))
        final = state.get("final_review")
        if final:
            lines = ["## 总验收", "", final["summary"]]
            lines += [f"- 需要处理：{p}" for p in final["problems"]]
            parts.append("\n".join(lines))
        if self.payload["skipped_counterexamples"]:
            parts.append(
                "## 没处理的反例\n\n"
                + "\n".join(
                    f"- {s['id']}：{s['reason']}" for s in self.payload["skipped_counterexamples"]
                )
            )
        try:
            stat = gitops.git(self.worktree, "diff", "--stat", state["base"], "HEAD").strip()
        except GitError:
            stat = "（读取失败）"
        root, tree, branch = self.root, state["worktree"], state["branch"]
        steps: list[str] = []
        if state["status"] == "waiting":
            steps.append("在终端里重新运行 execute，会显示改动并问你能不能运行；也可以在界面里看完点同意。")
        if state["status"] == "blocked" and self.shared:
            steps.append(f"没通过的改动存在 `{self.session / LOG_DIR}` 里。重新运行 execute 会接着做。")
        elif state["status"] == "blocked":
            steps.append(
                "没通过的改动还留在隔离目录里，没有提交。查看：\n\n"
                f"```\ngit -C \"{tree}\" diff HEAD\n```\n\n"
                "可以自己在隔离目录里改好（不用提交），也可以不管它，然后重新运行 execute："
                "会先检查和验收现有改动，没通过再让模型接着改。"
            )
        if state["head"] != state["base"]:
            steps.append(
                "查看已通过的改动：\n\n"
                f"```\ngit -C \"{root}\" diff {state['base'][:10]} {branch}\n```\n\n"
                "合并到你当前的分支：\n\n"
                f"```\ngit -C \"{root}\" merge {branch}\n```"
            )
        steps.append(
            "不要了，或合并完清理（会删掉隔离目录里没提交的内容）：\n\n"
            f"```\ngit -C \"{root}\" worktree remove --force \"{tree}\"\n"
            f"git -C \"{root}\" branch -D {branch}\n```"
        )
        parts += [
            f"## 改动统计\n\n```\n{stat or '（还没有提交）'}\n```",
            "## 接下来\n\n" + "\n\n".join(steps),
            f"每一步的 diff、检查输出和验收原文在 `{self.session / LOG_DIR}`。",
        ]
        (self.session / RESULT_FILE).write_text("\n\n".join(parts) + "\n", encoding="utf-8")


async def execute_session(
    session: Path,
    *,
    models: dict[str, ModelSpec],
    roles: dict[str, str],
    usage: Usage,
    allow_same_family: bool = False,
    team: dict[str, Any] | None = None,
    client: RoomClient | None = None,
    confirm: Callable[[str, str], bool] | None = None,
    options: dict[str, bool] | None = None,
) -> str:
    """执行已确认的任务清单，返回 done / attention / blocked / waiting。"""
    if not (session / TASKS_FILE).is_file():
        raise ExecuteError(f"没有 {TASKS_FILE}，请先运行 split")
    coder = models[roles["coder"]]
    reviewers = [models[a] for a in aliases_of(roles["reviewer"])]
    assigned = {t.get("assignee", "") for t in _read_json(session / TASKS_FILE)["tasks"]}
    writers = {coder.alias: coder.family} if "" in assigned else {}
    writers.update({a: (team or {})[a]["family"] for a in assigned if a in (team or {})})
    same = [name for name, family in writers.items()
            if all(r.family == family for r in reviewers)]
    if same and not allow_same_family:
        raise ExecuteError(
            f"写代码的 {'、'.join(same)} 和验收的 {'、'.join(r.alias for r in reviewers)} 是同一厂家，容易一起漏掉问题。\n"
            "请改 ROLE_REVIEWER；如果你只有一家可用，加 --allow-same-family 继续"
        )
    with _session_lock(session):
        try:
            executor = Executor(session, models, roles, usage, team, client, confirm, options)
            status = await executor.run()
        except BaseException as exc:
            progress.current.finish("failed", str(exc) or "已停止")
            raise
    message = "全部完成" if status == "done" else "有需要你处理的问题，见 result.md"
    progress.current.finish("done" if status == "done" else "attention", message)
    return status


__all__ = [
    "ExecuteError",
    "GitError",
    "LLMError",
    "approve_session",
    "call_range",
    "execute_session",
    "split_session",
]
