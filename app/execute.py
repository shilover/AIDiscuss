"""方案之后的执行阶段：拆任务 -> 人确认 -> 实现 + 检查 + 验收。

改动只发生在独立的 worktree 和分支里，不合并、不推送。
能用程序判断的（改了哪些文件、检查是否通过、提交是否被动过）都不问模型。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator

from rich.console import Console

from . import gitops, progress
from .config import ModelSpec
from .context import validate_evidence
from .gitops import GitError
from .llm import LLMError, complete, complete_json, run_blocking, run_process
from .orchestrator import Usage, _headline, _load_history, _load_legacy_state
from .prompts import SYSTEM, index_counterexamples, render_speech, render_task
from .schemas import Judgment, ReviewReport, Speech, Task, TaskPlan

console = Console()

TASKS_FILE = "tasks.json"
TASKS_MD = "tasks.md"
APPROVAL_FILE = "approval.json"
EXEC_STATE_FILE = "execute_state.json"
RESULT_FILE = "result.md"
LOG_DIR = "execute"

MAX_TASKS = 6
MAX_REWORK = 2          # 每个任务最多返工次数
REMOTE_FILES_LIMIT = 120_000  # 附给联机验收者的文件全文上限
DIFF_LIMIT = 60_000     # 交给验收者的 diff 字符上限
OUTPUT_TAIL = 4_000     # 检查输出只保留末尾
DEFAULT_ANSWER = "由实现者按最小改动自行判断，并在说明里写清楚选择"


class ExecuteError(RuntimeError):
    """需要用户处理才能继续的问题，直接显示给用户。"""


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
    return None


def validate_plan(plan: TaskPlan, repo: Path, valid_ids: set[str]) -> list[str]:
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
        unknown = [c for c in task.counterexamples if c not in valid_ids]
        if unknown:
            problems.append(f"{label} 引用了不存在或未成立的反例: {', '.join(unknown)}")

    covered = {c for task in plan.tasks for c in task.counterexamples}
    skipped = {s.id for s in plan.skipped_counterexamples if s.reason.strip()}
    missing = sorted(valid_ids - covered - skipped)
    if missing:
        problems.append(f"这些成立的反例没有归到任务，也没说明为什么不处理: {', '.join(missing)}")
    return problems


def _split_prompt(data: dict[str, Any]) -> str:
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
        ]
    )


async def split_session(
    session: Path,
    *,
    models: dict[str, ModelSpec],
    roles: dict[str, str],
    checks: list[str],
    setup: list[str],
    usage: Usage,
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
    base_prompt = _split_prompt(data)
    prompt, plan, problems = base_prompt, TaskPlan(), []
    for attempt in range(2):
        console.print(f"  拆任务（{spec.alias}，第 {attempt + 1} 次）")
        usage.add(SYSTEM["splitter"], prompt)
        plan = await complete_json(spec, SYSTEM["splitter"], prompt, TaskPlan, cwd=repo)
        problems = validate_plan(plan, repo, valid_ids)
        if not problems:
            break
        for problem in problems:
            console.print(f"  [yellow]- {problem}[/yellow]")
        prompt = (
            f"{base_prompt}\n\n# 上一次的结果\n{plan.model_dump_json(indent=1)}\n\n"
            "# 必须修正的问题\n" + "\n".join(f"- {p}" for p in problems)
        )
    if problems:
        raise ExecuteError("任务清单两次都不合格，没有写出文件：\n- " + "\n- ".join(problems))

    payload = {
        "version": 1,
        "title": _headline(data["requirement"]),
        "repo": str(repo),
        "setup": setup,
        "checks": checks,
        "questions": [{"q": q, "a": ""} for q in data["judgment"].open_questions],
        "tasks": [t.model_dump() for t in plan.tasks],
        "skipped_counterexamples": [s.model_dump() for s in plan.skipped_counterexamples],
    }
    _write_json(session / TASKS_FILE, payload)
    (session / APPROVAL_FILE).unlink(missing_ok=True)
    write_tasks_md(session, payload)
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
        extra = ""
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


def call_range(count: int) -> tuple[int, int]:
    """预计模型调用次数：每个任务 2 次起，加上返工和总验收。"""
    final = 1 if count > 1 else 0
    return 2 * count + final, 2 * (MAX_REWORK + 1) * count + final


def approve_session(session: Path, *, ask: Callable[[str], str]) -> bool:
    """逐个回答未决问题，再确认。ask 负责取得用户输入。"""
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
            "at": datetime.now().isoformat(timespec="seconds"),
        },
    )
    return True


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


def _worktree_location(root: Path, session: Path) -> tuple[Path, str]:
    """决定 worktree 目录和分支名，避开已存在的。"""
    match = re.match(r"\d{8}-\d{6}", session.name)
    slug = match.group(0) if match else re.sub(r"[^A-Za-z0-9]+", "-", session.name).strip("-")
    slug = slug[:32] or "session"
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
    ) -> None:
        self.session = session
        self.coder = models[roles["coder"]]
        self.reviewer = models[roles["reviewer"]]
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
        worktree, branch = _worktree_location(self.root, self.session)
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
        self.state["status"] = "running"
        self.save()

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
                parts.append(f"## {name[len(self.prefix):]}\n（太大或不是文本，没有附上）")
                continue
            room -= len(numbered)
            parts.append(f"## {name[len(self.prefix):]}\n{numbered}")
        return "\n\n".join(parts)

    async def review(
        self, scope: str, diff: str, checks: str, ce_ids: list[str]
    ) -> tuple[ReviewReport, list[str]]:
        """返回 (验收报告, 必须修正的问题)。没有有效依据的问题降为参考。"""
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
        if self.reviewer.is_remote:
            prompt += "\n\n" + self.changed_file_text()
        self.usage.add(SYSTEM["reviewer"], prompt)
        step = progress.current.begin("验收", self.reviewer.alias)
        report = await complete_json(
            self.reviewer, SYSTEM["reviewer"], prompt, ReviewReport, cwd=self.workdir
        )
        blocking: list[str] = []
        for issue in report.issues:
            issue.evidence = validate_evidence(self.workdir, issue.evidence)
            if issue.severity == "blocking" and not issue.evidence:
                issue.severity = "minor"
                issue.text += "（没有给出有效的代码位置，降为参考）"
            if issue.severity == "blocking":
                blocking.append(f"{issue.text}（{', '.join(issue.evidence)}）")
        answered = {c.id: c for c in report.counterexamples}
        for ce in ce_ids:
            check = answered.get(ce)
            if check is None:
                blocking.append(f"反例 {ce} 没有得到验收结论，请确认已经防住")
            elif not check.covered:
                blocking.append(f"反例 {ce} 没有防住：{check.reason}")
        report.verdict = "changes" if blocking else "pass"
        progress.current.end(step, not blocking, blocking[0] if blocking else report.summary)
        return report, blocking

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
        console.print(f"  [dim]{task.id} 验收（{self.reviewer.alias}）[/dim]")
        report, blocking = await self.review(
            render_task(task), diff, checks, task.counterexamples
        )
        self.log(f"{tag}.review.json", report.model_dump_json(indent=2))
        info["review"] = report.model_dump()
        if blocking:
            return blocking
        try:
            info["commit"] = gitops.commit(self.worktree, f"{task.id} {task.title}".strip())
        except GitError as exc:
            return [f"提交没有成功，可能是仓库的提交钩子拦下的：{exc}"]
        self.state["head"] = info["commit"]
        return []

    async def run_task(self, task: Task) -> bool:
        info = self.state["tasks"][task.id]
        console.rule(f"[bold cyan]{task.id} {task.title}")
        progress.current.stage(f"{task.id} {task.title}")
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
            scope, diff, "每个任务完成时检查命令都已通过", list(dict.fromkeys(ids))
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
            finished = True
            for task in self.tasks:
                if self.state["tasks"][task.id]["status"] == "done":
                    continue
                if not await self.run_task(task):
                    finished = False
                    break
            if finished:
                clean = await self.final_review()
                self.state["status"] = "done" if clean else "attention"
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
            "interrupted": "中途停止，重新运行 execute 可以继续",
        }
        names = {"pending": "未开始", "running": "未完成", "done": "通过", "blocked": "需要人处理"}
        state = self.state
        parts = [
            f"# 执行结果：{self.payload['title']}",
            f"**{labels.get(state['status'], state['status'])}**",
            "\n".join(
                [
                    f"- 仓库：`{self.repo}`",
                    f"- 隔离目录：`{state['worktree']}`",
                    f"- 分支：`{state['branch']}`，从 `{state['base'][:10]}` 开始",
                    f"- 写代码：{self.coder.alias}；验收：{self.reviewer.alias}"
                    + ("（同一厂家，验收参考价值有限）"
                       if self.coder.family == self.reviewer.family else ""),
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
            lines.append(f"- 实现次数：{info['attempts']}")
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
        if state["status"] == "blocked":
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
) -> str:
    """执行已确认的任务清单，返回 done / attention / blocked。"""
    if not (session / TASKS_FILE).is_file():
        raise ExecuteError(f"没有 {TASKS_FILE}，请先运行 split")
    coder, reviewer = models[roles["coder"]], models[roles["reviewer"]]
    if not coder.can_write:
        raise ExecuteError(f"{coder.alias} 不能用来写代码，请改 ROLE_CODER 或运行 setup")
    if coder.family == reviewer.family and not allow_same_family:
        raise ExecuteError(
            f"写代码的 {coder.alias} 和验收的 {reviewer.alias} 是同一厂家，容易一起漏掉问题。\n"
            "请改 ROLE_REVIEWER；如果你只有一家可用，加 --allow-same-family 继续"
        )
    with _session_lock(session):
        try:
            status = await Executor(session, models, roles, usage).run()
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
