r"""执行阶段测试：真实的临时 git 仓库 + 假模型，不消耗额度。

用法：
    .venv\Scripts\python.exe evals\execute_test.py
"""
from __future__ import annotations

import asyncio
import faulthandler
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import execute as ex  # noqa: E402
from app import gitops  # noqa: E402
from app.config import ModelSpec, aliases_of, build_models, suggest_roles  # noqa: E402
from app.llm import LLMError, _build_cli_invocation, run_process  # noqa: E402
from app.orchestrator import Usage, _dump_history  # noqa: E402
from app.schemas import (  # noqa: E402
    CounterExample,
    CounterExampleVerdict,
    Judgment,
    ReviewReport,
    SkepticReport,
    Speech,
    TaskPlan,
)
from app.setup_env import hint_for, update_env  # noqa: E402

PY = f'"{sys.executable}"'
CHECK = f"{PY} check.py"
TASK1 = {
    "id": "T1", "title": "修正加法", "goal": "add 返回两数之和",
    "files": ["src/calc.py"], "acceptance": ["add(2, 3) == 5"],
    "counterexamples": ["CE-1"],
}
TASK2 = {
    "id": "T2", "title": "加乘法", "goal": "新增 mul",
    "files": ["src/calc.py"], "new_files": ["src/说明 文档.md"],
    "depends_on": ["T1"], "acceptance": ["mul(2, 3) == 6"],
}
GOOD_ADD = "def add(a, b):\n    return a + b\n"
GOOD_MUL = GOOD_ADD + "\n\ndef mul(a, b):\n    return a * b\n"


async def fake_complete(spec, system, user, *, cwd=None, write=False, **_):  # noqa: ANN001
    assert write and cwd
    return spec.run(user, Path(cwd))


async def fake_complete_json(spec, system, user, schema, *, cwd=None, **_):  # noqa: ANN001
    return schema.model_validate(spec.run(user, Path(cwd) if cwd else None))


ex.complete = fake_complete
ex.complete_json = fake_complete_json
ex.console.quiet = True


class Case:
    """一个独立的仓库 + 讨论会话。"""

    def __init__(self, base: Path, name: str, tasks: list[dict], subdir: str = "") -> None:
        self.top = base / name / "我的 仓库"
        self.repo = self.top / subdir if subdir else self.top
        self.session = base / name / "会话" / "20260101-000000_测试"
        (self.repo / "src").mkdir(parents=True)
        self.session.mkdir(parents=True)
        self.write("src/calc.py", "def add(a, b):\n    return a - b\n")
        self.write("other.txt", "keep\n")
        # 基线必须通过：检查只在标记改好后才验证结果
        self.write(
            "check.py",
            "import sys\nsys.path.insert(0, 'src')\nimport calc\n"
            "ok = calc.add(2, 3) in (-1, 5)\nprint('add', calc.add(2, 3))\nsys.exit(0 if ok else 1)\n",
        )
        self.git("init", "-q", "-b", "main")
        self.git("add", "-A")
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
        history = [
            Speech(role="implementer", proposal="改 add"),
            SkepticReport(counterexamples=[
                CounterExample(scenario="负数相加", failure="结果错"),
                CounterExample(scenario="不成立的", failure="无"),
            ]),
        ]
        judgment = Judgment(
            final_approach="改对 add",
            open_questions=["要不要支持小数？"],
            counterexample_verdicts=[
                CounterExampleVerdict(id="CE-1", verdict="valid"),
                CounterExampleVerdict(id="CE-2", verdict="invalid"),
            ],
        )
        state = {"requirement": "# 需求：修加法", "repo": str(self.repo),
                 "history": _dump_history(history)}
        (self.session / "state.json").write_text(json.dumps(state), encoding="utf-8")
        (self.session / "judgment.json").write_text(judgment.model_dump_json(), encoding="utf-8")
        self.plan = {"tasks": tasks}
        self.remote_review = False
        self.coder_calls: list[str] = []
        self.review_calls: list[str] = []
        self.coder = lambda n, user, cwd: (cwd / "src/calc.py").write_text(GOOD_ADD, "utf-8")
        self.review = lambda n, user: passing(user)

    def write(self, name: str, text: str) -> None:
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=self.top, check=True, capture_output=True, encoding="utf-8"
        ).stdout

    def models(self) -> tuple[dict, dict]:
        def coder(user: str, cwd: Path) -> str:
            self.coder_calls.append(user)
            self.coder(len(self.coder_calls), user, cwd)
            return "改好了"

        def reviewer(user: str, cwd: Path | None) -> dict:
            self.review_calls.append(user)
            return self.review(len(self.review_calls), user)

        def spec(alias: str, family: str, run) -> SimpleNamespace:  # noqa: ANN001
            return SimpleNamespace(alias=alias, family=family, can_write=True, run=run,
                                   ready=True, is_remote=self.remote_review and alias == "r")

        models = {
            "s": spec("s", "x", lambda user, cwd: self.plan),
            "c": spec("c", "a", coder),
            "r": spec("r", "b", reviewer),
        }
        return models, {"splitter": "s", "coder": "c", "reviewer": "r"}

    def split(self, checks: list[str] | None = None, setup: list[str] | None = None) -> None:
        models, roles = self.models()
        asyncio.run(ex.split_session(
            self.session, models=models, roles=roles, usage=Usage(),
            checks=[CHECK] if checks is None else checks, setup=setup or [],
        ))

    def approve(self, reply: str = "yes") -> bool:
        return ex.approve_session(self.session, ask=lambda q: reply if "yes" in q else "")

    def execute(self, **kwargs) -> str:  # noqa: ANN003
        models, roles = self.models()
        return asyncio.run(ex.execute_session(
            self.session, models=models, roles=roles, usage=Usage(), **kwargs
        ))

    def ready(self, **kwargs) -> "Case":  # noqa: ANN003
        self.split(**kwargs)
        assert self.approve()
        return self

    @property
    def state(self) -> dict:
        return json.loads((self.session / "execute_state.json").read_text(encoding="utf-8"))

    @property
    def result(self) -> str:
        return (self.session / "result.md").read_text(encoding="utf-8")

    def snapshot(self) -> tuple[str, str, str]:
        return self.git("rev-parse", "HEAD"), self.git("branch", "--show-current"), self.git(
            "status", "--porcelain"
        )


def passing(user: str) -> dict:
    ids = [i for i in ("CE-1", "CE-2") if f"[{i}]" in user]
    return {"verdict": "pass", "summary": "可以",
            "counterexamples": [{"id": i, "covered": True, "reason": "看过"} for i in ids]}


def raises(func, text: str) -> None:  # noqa: ANN001
    try:
        func()
    except (ex.ExecuteError, ex.GitError, LLMError) as exc:
        assert text in str(exc), f"错误信息里没有 {text!r}: {exc}"
        return
    raise AssertionError(f"应该报错: {text}")


# ---------------------------------------------------------------- 正常流程


def test_happy_path(base: Path) -> None:
    case = Case(base, "happy", [TASK1, TASK2])

    def coder(n: int, user: str, cwd: Path) -> None:
        (cwd / "src/calc.py").write_text(GOOD_ADD if n == 1 else GOOD_MUL, "utf-8")
        if n == 2:
            (cwd / "src/说明 文档.md").write_text("乘法", "utf-8")

    case.coder = coder
    case.write("other.txt", "用户自己没提交的改动\n")
    before = case.snapshot()
    case.ready()
    assert case.execute() == "done"
    assert case.snapshot() == before, "原仓库不能有任何变化"
    assert (case.repo / "src/calc.py").read_text("utf-8").endswith("a - b\n")
    state = case.state
    assert [t["status"] for t in state["tasks"].values()] == ["done", "done"]
    files = case.git("-c", "core.quotepath=false", "diff", "--name-only", "main", state["branch"])
    assert files.split("\n")[:2] == ["src/calc.py", "src/说明 文档.md"], files
    assert len(case.review_calls) == 3, "两个任务各一次 + 总验收"
    assert "全部完成" in case.result and "原仓库的状态有变化" not in case.result
    assert ex.DEFAULT_ANSWER in case.coder_calls[0], "未决问题的回答要交给实现者"
    # 已完成的再跑一次不会重做
    assert case.execute() == "done" and len(case.coder_calls) == 2


def test_subdirectory(base: Path) -> None:
    case = Case(base, "subdir", [TASK1], subdir="packages/app")
    case.ready()
    assert case.execute() == "done"
    out = case.git("diff", "--name-only", "main", case.state["branch"]).strip()
    assert out == "packages/app/src/calc.py", out


def test_single_task_skips_final_review(base: Path) -> None:
    case = Case(base, "single", [TASK1]).ready()
    assert case.execute() == "done" and len(case.review_calls) == 1


# ---------------------------------------------------------------- 返工和越界


def test_out_of_scope_then_fixed(base: Path) -> None:
    case = Case(base, "scope", [TASK1])

    def coder(n: int, user: str, cwd: Path) -> None:
        (cwd / "src/calc.py").write_text(GOOD_ADD, "utf-8")
        # 换行符和原来不同但内容一样，不能算改动
        (cwd / "other.txt").write_bytes(b"changed\n" if n == 1 else b"keep\n")
        (cwd / "临时 试验.txt").write_text("scratch", "utf-8")

    case.coder = coder
    assert case.ready().execute() == "done"
    assert len(case.coder_calls) == 2 and "other.txt" in case.coder_calls[1]
    assert len(case.review_calls) == 1, "越界时不该浪费一次验收"
    files = case.git("diff", "--name-only", "main", case.state["branch"]).split()
    assert files == ["src/calc.py"], "多建的临时文件要移除"
    assert "临时 试验.txt" in case.result


def test_agent_commit_is_undone(base: Path) -> None:
    case = Case(base, "commit", [TASK1])

    def coder(n: int, user: str, cwd: Path) -> None:
        (cwd / "src/calc.py").write_text(GOOD_ADD, "utf-8")
        (cwd / "other.txt").write_text("偷偷改\n", "utf-8")
        subprocess.run(["git", "add", "-A"], cwd=cwd, check=True, capture_output=True)
        subprocess.run(
            ["git", "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-qm", "sneaky"],
            cwd=cwd, check=True, capture_output=True,
        )

    case.coder = coder
    assert case.ready().execute() == "blocked"
    assert "other.txt" in case.coder_calls[1], "提交里的越界改动也要查出来"
    assert "sneaky" not in case.git("log", "--format=%s", case.state["branch"])


def test_rework_limit(base: Path) -> None:
    case = Case(base, "limit", [TASK1, TASK2])
    case.coder = lambda n, user, cwd: None
    assert case.ready().execute() == "blocked"
    assert len(case.coder_calls) == 1 + ex.MAX_REWORK
    assert case.state["tasks"]["T2"]["status"] == "pending", "前面没过不能做后面的"
    assert "没有产生任何改动" in case.result and "merge" not in case.result


def test_continue_after_blocked(base: Path) -> None:
    case = Case(base, "blocked", [TASK1])
    bad = lambda n, user, cwd: (cwd / "src/calc.py").write_text("def add(a, b):\n    return 7\n", "utf-8")  # noqa: E731
    case.coder = bad
    assert case.ready().execute() == "blocked" and len(case.coder_calls) == 3
    # 不改直接重跑：模型接着做，能看到上次的问题
    assert case.execute() == "blocked" and len(case.coder_calls) == 6
    assert "add 7" in case.coder_calls[3]
    # 用户自己在隔离目录里改好：只验收，不再调用实现者
    (Path(case.state["worktree"]) / "src/calc.py").write_text(GOOD_ADD, "utf-8")
    assert case.execute() == "done" and len(case.coder_calls) == 6
    assert "merge" in case.result


def test_failed_check_feedback(base: Path) -> None:
    case = Case(base, "check", [TASK1])
    case.coder = lambda n, user, cwd: (cwd / "src/calc.py").write_text(
        "def add(a, b):\n    return 99\n" if n == 1 else GOOD_ADD, "utf-8"
    )
    assert case.ready().execute() == "done"
    assert "add 99" in case.coder_calls[1], "检查输出要交回给实现者"


def test_review_blocks_and_evidence(base: Path) -> None:
    case = Case(base, "review", [TASK1])

    def review(n: int, user: str) -> dict:
        report = passing(user)
        if n == 1:
            report.update(verdict="changes", issues=[
                {"text": "真问题", "evidence": ["src/calc.py:2"], "severity": "blocking"},
                {"text": "编造的问题", "evidence": ["src/none.py:9"], "severity": "blocking"},
            ])
        return report

    case.review = review
    case.coder = lambda n, user, cwd: (cwd / "src/calc.py").write_text(
        GOOD_ADD + "\n" * (n - 1), "utf-8"
    )
    assert case.ready().execute() == "done"
    assert "真问题" in case.coder_calls[1] and "编造的问题" not in case.coder_calls[1]


def test_several_reviewers(base: Path) -> None:
    """几家同时验收：谁提的硬伤都要改，写代码的那家不参加，一家出错不影响另一家。"""
    case = Case(base, "several", [TASK1]).ready()
    models, roles = case.models()
    seen: list[str] = []

    def second(user: str, cwd: Path | None) -> dict:
        seen.append("r2")
        if len(seen) == 1:
            return {**passing(user), "issues": [
                {"text": "第二家发现的", "evidence": ["src/calc.py:1"], "severity": "blocking"}]}
        if len(seen) == 2:
            raise LLMError("额度用完")
        return passing(user)

    def own(user: str, cwd: Path | None) -> dict:
        raise AssertionError("写代码的那家不能验收自己的代码")

    models["r2"] = SimpleNamespace(**{**vars(models["r"]), "alias": "r2", "family": "z", "run": second})
    models["c2"] = SimpleNamespace(**{**vars(models["r"]), "alias": "c2", "family": "a", "run": own})
    roles["reviewer"] = "r, r2，c2"
    status = asyncio.run(ex.execute_session(
        case.session, models=models, roles=roles, usage=Usage()))
    assert status == "done", case.result
    assert len(case.coder_calls) == 2 and "[r2] 第二家发现的" in case.coder_calls[1]
    assert len(case.review_calls) == 2 and len(seen) == 2
    assert "r2 这次没能验收" in case.result and "r、r2、c2" in case.result


def test_merge_reviews(base: Path) -> None:
    def report(covered: bool) -> ex.ReviewReport:
        return ex.ReviewReport(summary="x", counterexamples=[{"id": "CE-1", "covered": covered}])

    for first, last in ((True, False), (False, True)):
        merged = ex.merge_reviews([("a", report(first)), ("b", report(last))], ["CE-1", "CE-2"])
        assert [(c.id, c.covered) for c in merged.counterexamples] == [("CE-1", False)]
    assert ex.merge_reviews([("a", report(True)), ("b", ex.ReviewReport())], ["CE-1"]).counterexamples[0].covered


def test_several_critics(base: Path) -> None:
    from unittest.mock import patch

    from app import orchestrator as orch

    async def fake(spec, system, user, schema, **_):  # noqa: ANN001, ANN003
        if schema is SkepticReport:
            if spec.alias == "bad":
                raise LLMError("用不了")
            return SkepticReport(counterexamples=[
                CounterExample(scenario=f"{spec.alias} 的反例", failure="坏", by="冒充")])
        return Speech(role="x", proposal=spec.alias)

    models = {a: SimpleNamespace(alias=a, model=a) for a in ("a", "b", "bad")}
    roles = {"architect": "a", "implementer": "b", "tester": "b", "skeptic": "a,b,bad"}
    ask = lambda: asyncio.run(orch._ask_all(base, models, roles, lambda role: role, Usage()))  # noqa: E731
    with patch.object(orch, "complete_json", fake):
        history = ask()
        assert len(history) == 4
        report = next(h for h in history if isinstance(h, SkepticReport))
        assert [c.by for c in report.counterexamples] == ["a", "b"]
        text = orch.render_history(history)
        assert "[CE-1]（a 提出）" in text and "[CE-2]（b 提出）" in text
        roles["skeptic"] = "a"
        report = next(h for h in ask() if isinstance(h, SkepticReport))
        assert report.counterexamples[0].by == "" and "提出）" not in orch.render_history([report])


def test_remote_reviewer_gets_files(base: Path) -> None:
    case = Case(base, "remote", [TASK1]).ready()
    case.remote_review = True
    assert case.execute() == "done"
    assert "## src/calc.py\n1: def add(a, b):\n2:     return a + b" in case.review_calls[0]
    assert "other.txt" not in case.review_calls[0]


def test_uncovered_counterexample_blocks(base: Path) -> None:
    case = Case(base, "ce", [TASK1])
    case.review = lambda n, user: {"verdict": "pass"}
    assert case.ready().execute() == "blocked"
    assert "CE-1" in case.result


def test_commit_hook_failure(base: Path) -> None:
    case = Case(base, "hook", [TASK1])
    hook = case.top / ".git/hooks/pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\necho hook-says-no >&2\nexit 1\n", "utf-8", newline="\n")
    hook.chmod(0o755)
    assert case.ready().execute() == "blocked"
    assert "hook-says-no" in case.coder_calls[1]


# ---------------------------------------------------------------- 拒绝执行


def test_requires_approval(base: Path) -> None:
    case = Case(base, "approval", [TASK1])
    case.split()
    raises(case.execute, "还没有确认")
    assert not case.approve("no")
    raises(case.execute, "还没有确认")
    assert case.approve()
    path = case.session / "tasks.json"
    path.write_text(path.read_text("utf-8").replace("修正加法", "别的"), "utf-8")
    raises(case.execute, "又被改过")


def test_dirty_target(base: Path) -> None:
    case = Case(base, "dirty", [TASK1]).ready()
    case.write("src/calc.py", "# 用户正在改\n")
    raises(case.execute, "未提交的改动")
    assert not (case.session / "execute_state.json").exists()


def test_baseline_failure(base: Path) -> None:
    flag = base / "baseline-ok"
    command = f"{PY} -c \"import os,sys; sys.exit(0 if os.path.exists(r'{flag}') else 3)\""
    case = Case(base, "baseline", [TASK1]).ready(checks=[command])
    raises(case.execute, "改动前")
    assert not case.coder_calls
    flag.write_text("x")  # 修好环境后续跑
    assert case.execute() == "done"


def test_same_family(base: Path) -> None:
    case = Case(base, "family", [TASK1]).ready()
    models, roles = case.models()
    roles["reviewer"] = "c"
    raises(lambda: asyncio.run(ex.execute_session(
        case.session, models=models, roles=roles, usage=Usage())), "同一厂家")


def test_not_a_repo(base: Path) -> None:
    case = Case(base, "norepo", [TASK1])
    # Windows 上 .git 里有只读文件，改名即可让它不再是仓库
    (case.top / ".git").rename(case.top / "git-moved")
    raises(case.split, "不是 git 仓库")


def test_plan_validation(base: Path) -> None:
    case = Case(base, "plan", [TASK1])
    case.write("untracked.py", "x\n")
    case.write(".gitignore", "*.log\n")

    def problems(**change) -> str:  # noqa: ANN003
        plan = TaskPlan(tasks=[{**TASK1, **change}])
        return "\n".join(ex.validate_plan(plan, case.repo, {"CE-1"}))

    assert problems() == ""
    assert "不存在" in problems(files=["src/nope.py"])
    assert "没有纳入 git" in problems(files=["untracked.py"])
    assert "越出仓库" in problems(files=["../x.py"])
    assert "越出仓库" in problems(files=["C:/x.py"])
    for path in (".git/config", ".GIT/hooks/pre-commit", ".git./config", "sub/.Git /x"):
        assert "不能修改 .git" in problems(new_files=[path]), path
    assert "已经存在" in problems(new_files=["src/calc.py"])
    assert "忽略" in problems(new_files=["a.log"])
    assert "排在它后面" in problems(depends_on=["T9"])
    assert "没有归到任务" in problems(counterexamples=[])
    plan = TaskPlan(tasks=[{**TASK1, "files": [".\\SRC\\Calc.py"]}])
    assert not ex.validate_plan(plan, case.repo, {"CE-1"})
    assert plan.tasks[0].files == ["src/calc.py"], "分隔符和大小写要规范成 git 里的样子"


# ---------------------------------------------------------------- 中断和进程


def test_interrupt_and_resume(base: Path) -> None:
    case = Case(base, "resume", [TASK1, TASK2])

    def coder(n: int, user: str, cwd: Path) -> None:
        if n == 2:
            (cwd / "src/calc.py").write_text("写到一半", "utf-8")
            (cwd / "垃圾.txt").write_text("半成品", "utf-8")
            raise LLMError("额度用完")
        (cwd / "src/calc.py").write_text(GOOD_ADD if n == 1 else GOOD_MUL, "utf-8")

    case.coder = coder
    case.ready()
    raises(case.execute, "额度用完")
    assert case.state["status"] == "interrupted" and "可以继续" in case.result
    assert case.execute() == "done"
    assert len(case.coder_calls) == 3, "已完成的任务不能重做"
    patch = next((case.session / "execute").glob("leftover-*.patch")).read_text("utf-8")
    assert "写到一半" in patch and "半成品" in patch, "没完成的改动要留底"
    assert not (Path(case.state["worktree"]) / "垃圾.txt").exists()


def test_check_artifacts_are_not_changes(base: Path) -> None:
    case = Case(base, "noise", [TASK1])
    command = f"{PY} -c \"import time; open('report-%d.xml' % time.time_ns(), 'w').close()\""
    case.coder = lambda n, user, cwd: (cwd / "src/calc.py").write_text(
        GOOD_ADD + "\n" * n, "utf-8"
    )
    case.review = lambda n, user: passing(user) if n > 1 else {
        "issues": [{"text": "再改", "evidence": ["src/calc.py:1"]}],
        "counterexamples": [{"id": "CE-1", "covered": True}],
    }
    assert case.ready(checks=[command]).execute() == "done"
    out = case.git("diff", "--name-only", "main", case.state["branch"]).split()
    assert out == ["src/calc.py"], out


def test_repo_placeholder(base: Path) -> None:
    case = Case(base, "placeholder", [TASK1])
    ok, output = ex.run_commands([f'{PY} "{{repo}}/check.py"'], case.repo, case.repo)
    assert ok and "add -1" in output, output


def test_session_lock(base: Path) -> None:
    with ex._session_lock(base):
        def second() -> None:
            with ex._session_lock(base):
                pass
        raises(second, "正在被另一个")


def test_timeout_kills_grandchildren(base: Path) -> None:
    target = base / "beat.txt"
    child = f"import time\nwhile True:\n    open({str(target)!r}, 'a').write('x')\n    time.sleep(0.05)\n"
    parent = f"import subprocess, sys\nsubprocess.run([sys.executable, '-c', {child!r}])\n"
    try:
        run_process([sys.executable, "-c", parent], timeout=3)
        raise AssertionError("应该超时")
    except subprocess.TimeoutExpired:
        pass
    time.sleep(0.5)
    size = target.stat().st_size
    assert size > 0, "孙进程应该启动过"
    time.sleep(0.7)
    assert target.stat().st_size == size, "超时后孙进程还在写文件"


# ---------------------------------------------------------------- 换电脑、换账号


def _spec(alias: str, family: str, write: bool = False) -> ModelSpec:
    return ModelSpec(alias=alias, family=family, transport="cli", cli_command=("x",),
                     cli_write_command=("x",) if write else ())


def test_role_suggestions(base: Path) -> None:
    every = {
        "claude": _spec("claude", "anthropic", True), "codex": _spec("codex", "openai", True),
        "deepseek": _spec("deepseek", "deepseek", True), "gemini": _spec("gemini", "google"),
        "sonnet": _spec("sonnet", "anthropic"), "opus": _spec("opus", "anthropic"),
        "gpt": _spec("gpt", "openai"),
    }
    names = list(every)
    for mask in range(1, 1 << len(names)):
        have = {n: every[n] for i, n in enumerate(names) if mask >> i & 1}
        roles = suggest_roles(have)
        families = {s.family for s in have.values()}
        used = {a for value in roles.values() for a in aliases_of(value)}
        assert used <= set(have), (have.keys(), roles)
        critics = {have[a].family for a in aliases_of(roles["skeptic"])}
        if len(families) > 1:
            assert have[roles["architect"]].family != have[roles["implementer"]].family, roles
            for role in ("architect", "implementer"):  # 每个方案都有另一家来挑
                assert critics - {have[roles[role]].family}, roles
            assert len(critics) == len(aliases_of(roles["skeptic"])) == 2, roles
        if any(s.can_write for s in have.values()):
            assert have[roles["coder"]].can_write
            if len(families) > 1:
                judges = [have[a].family for a in aliases_of(roles["reviewer"])]
                assert have[roles["coder"]].family not in judges, roles
                assert len(set(judges)) == len(judges) == min(2, len(families) - 1), roles
        else:
            assert "coder" not in roles
    assert suggest_roles({}) == {}


def test_update_env(base: Path) -> None:
    path = base / ".env"
    path.write_text("# 说明\nDEEPSEEK_API_KEY=secret\nROLE_JUDGE=claude\n# ROLE_HOST=x\nROLE_JUDGE=old\n", "utf-8")
    update_env(path, {"ROLE_JUDGE": "codex", "ROLE_HOST": "deepseek"})
    lines = path.read_text("utf-8").splitlines()
    assert "DEEPSEEK_API_KEY=secret" in lines and "# 说明" in lines
    assert [line for line in lines if line.startswith("ROLE_")] == ["ROLE_JUDGE=codex", "ROLE_HOST=deepseek"]
    assert "ROLE_JUDGE=claude" in (base / ".env.bak").read_text("utf-8")


def test_invocations(base: Path) -> None:
    models = build_models()
    for alias in ("claude", "deepseek", "gemini", "codex"):
        read, _, _ = _build_cli_invocation(models[alias], "系统", "正文", str(base))
        assert "workspace-write" not in read and "acceptEdits" not in read, read
    argv, stdin, result = _build_cli_invocation(models["codex"], "系统", "正文", str(base), write=True)
    assert argv[-1] == "-" and "workspace-write" in argv and stdin == "系统\n\n正文"
    assert result and str(result) in argv
    assert dict(models["deepseek"].cli_env) == {"DSH_PERMISSION_MODE": "read-only"}
    assert not models["gemini"].can_write


def test_cli_location(base: Path) -> None:
    """换安装目录：<名字>_PATH 优先；Codex 桌面版取最新的一份。单独进程里测，避免影响别的用例。"""
    app = base / "local"
    for index, name in enumerate(("aaa", "bbb")):
        exe = app / "OpenAI/Codex/bin" / name / "codex.exe"
        exe.parent.mkdir(parents=True)
        exe.write_text("")
        os.utime(exe, (1000 + index, 1000 + index))
    code = "from app.config import resolve_cli; print(resolve_cli('codex'))"
    env = {**os.environ, "LOCALAPPDATA": str(app), "PYTHONIOENCODING": "utf-8",
           "PATH": str(base / "empty"), "PYTHONUTF8": "1"}
    env.pop("CODEX_PATH", None)

    def run(extra: dict) -> str:
        return subprocess.run([sys.executable, "-c", code], cwd=ROOT, env={**env, **extra},
                              capture_output=True, encoding="utf-8", check=True).stdout.strip()

    assert Path(run({})).parent.name == "bbb"
    assert run({"CODEX_PATH": str(base / "自己装的" / "codex")}).endswith("codex")
    assert "自己装的" in run({"CODEX_PATH": str(base / "自己装的" / "codex")})


def test_background_start(base: Path) -> None:
    """skill 包装脚本的 start：用假的 app.cli 记下收到的参数，确认各命令都能后台运行。"""
    home = base / "home"
    (home / "app").mkdir(parents=True)
    (home / "app/__init__.py").write_text("", "utf-8")
    (home / "app/cli.py").write_text(
        "import json, sys\nprint(json.dumps(sys.argv[1:], ensure_ascii=False))\n", "utf-8")
    scripts = ROOT / "skills/aidiscuss/scripts"
    if sys.platform == "win32":
        shell = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(scripts / "aidiscuss.ps1")]
    else:
        shell = ["bash", str(scripts / "aidiscuss.sh")]
    env = {**os.environ, "AIDISCUSS_HOME": str(home), "PYTHONIOENCODING": "utf-8"}

    def start(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run([*shell, "start", *args], env=env, capture_output=True,
                              stdin=subprocess.DEVNULL, timeout=60)

    def received(folder: Path) -> list[str]:
        log = folder / "run.out.log"
        for _ in range(300):
            text = log.read_text("utf-8-sig").strip() if log.is_file() else ""
            if text:
                return json.loads(text)
            time.sleep(0.1)
        raise AssertionError("后台任务没有输出")

    cases = [
        ([], ["discuss"], "--out"),
        (["discuss"], ["discuss"], "--out"),
        (["run"], ["run"], "--out"),
        (["execute"], ["execute"], "--session"),
        (["assets", "make"], ["assets", "make"], "--session"),
    ]

    def check(case) -> None:  # noqa: ANN001
        number, (words, command, option) = case
        folder = base / f"输出 {number}"
        rest = ["--check", "npm test", option, str(folder)]
        result = start(*words, *rest)
        assert result.returncode == 0, result.stderr
        assert received(folder) == [*command, *rest]
        assert start(*words, "--check", "x").returncode != 0, "没给目录要报错"

    def refuse(words: list[str]) -> None:
        folder = base / "不该出现"
        assert start(*words, "--session", str(folder)).returncode != 0
        assert not folder.exists(), "确认只能由人做，不能放到后台"

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(check, enumerate(cases)))
        list(pool.map(refuse, (["approve"], ["assets", "approve"], ["assets"])))


def test_no_hardcoded_paths(base: Path) -> None:
    names = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True,
                           encoding="utf-8", check=True).stdout.split("\n")
    home = Path.home().name
    bad = []
    for name in filter(None, names):
        path = ROOT / name
        if name.startswith("evals/") or not path.is_file():
            continue
        text = path.read_text("utf-8", errors="ignore")
        if "UEProject" in text or f"Users\\{home}" in text:
            bad.append(name)
    assert not bad, f"写死了本机路径: {bad}"


def test_hints(base: Path) -> None:
    assert "限制" in hint_for("Your account is on hold")
    assert "验证" in hint_for("Verify your account to continue")
    assert hint_for("something else") == ""


def main() -> None:
    tests = [(n, f) for n, f in globals().items() if n.startswith("test_") and callable(f)]
    only = sys.argv[1:]
    if only:
        tests = [(n, f) for n, f in tests if any(word in n for word in only)]
    top = Path(tempfile.mkdtemp(prefix="aidiscuss_test_")).resolve()
    os.environ["AIDISCUSS_RUNTIME"] = str(top / "runtime")

    def run(item):  # noqa: ANN001, ANN202
        name, func = item
        base = top / name[5:]
        base.mkdir()
        started = time.time()
        try:
            func(base)
            return name, None, time.time() - started
        except Exception:  # noqa: BLE001
            return name, traceback.format_exc(limit=-4), time.time() - started

    failed = 0
    faulthandler.dump_traceback_later(240, exit=True)  # 卡住时打印每个线程停在哪，再退出
    with ThreadPoolExecutor(max_workers=min(6, os.cpu_count() or 2)) as pool:
        for name, error, seconds in pool.map(run, tests):
            print(f"[{'FAIL' if error else 'PASS'}] {name}  {seconds:.1f}s", flush=True)
            if error:
                failed += 1
                print(error)

    def writable(func, path, _):  # noqa: ANN001
        os.chmod(path, 0o700)
        func(path)

    shutil.rmtree(top, onexc=writable) if sys.version_info >= (3, 12) else shutil.rmtree(top, onerror=writable)
    print("\n全部通过" if not failed else f"\n{failed} 项失败")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    main()
