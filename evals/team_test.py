r"""三种协作方式、素材任务和本地模型的测试：真实的房间和 git 远端 + 假模型，不消耗额度。

用法：
    .venv\Scripts\python.exe evals\team_test.py [名字里的关键词 ...]
"""
from __future__ import annotations

import asyncio
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))

import execute_test as ex_test  # noqa: E402
from execute_test import CHECK, GOOD_ADD, GOOD_MUL, TASK1, TASK2, Case, passing  # noqa: E402
from room_test import main as run_tests  # noqa: E402
from room_test import Party, raises, wait  # noqa: E402

from app import assets, cluster, generators, gitops, patch, settings  # noqa: E402
from app import execute as ex  # noqa: E402
from app import remote as remote_mod  # noqa: E402
from app.config import ModelSpec, local_specs  # noqa: E402
from app.generators import Generator, Request, fill_workflow, generate, native_size  # noqa: E402
from app.llm import LLMError, complete  # noqa: E402
from app.orchestrator import Usage  # noqa: E402
from app.patch import CodePatch, PatchError  # noqa: E402

BOTH = {**TASK2, "files": [], "new_files": ["src/说明 文档.md"], "depends_on": [], "acceptance": ["有文档"]}


# ---------------------------------------------------------------- 补丁检查


def test_patch_rules(base: Path) -> None:
    tree = base / "tree"
    (tree / "src").mkdir(parents=True)
    (tree / "src/a.py").write_bytes(b"old\r\n")
    ok = {"src/a.py", "src/new.py", ".github/workflows/x.yml", ".GIT/config", "hooks/pre-commit", "aux.txt"}

    def check(path: str, data: bytes | None = b"x", hooks: str = "") -> None:
        patch.check({path: data}, ok | {path} if path.startswith("allow") else ok, tree, hooks)

    check("src/a.py")
    check("src/a.py", None)
    for bad in ("../x", "/etc/x", "C:/x", "src//a.py", "src/./a.py", "a\\b", ".GIT/config",
                ".github/workflows/x.yml", "aux.txt", "src/a.py ", "other.py", ".gitattributes"):
        raises(PatchError, lambda b=bad: check(b))
    raises(PatchError, lambda: check("hooks/pre-commit", hooks="./hooks/".strip("./")), "钩子")
    raises(PatchError, lambda: check("src/new.py", None), "不存在")
    raises(PatchError, lambda: check("src/new.py", b"k=sk-" + b"a" * 40), "密钥")
    raises(PatchError, lambda: patch.check({}, ok, tree), "没有产生")
    outside = base / "outside"
    outside.mkdir()
    link = tree / "link"
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)], check=True, capture_output=True)
    else:
        link.symlink_to(outside, target_is_directory=True)
    raises(PatchError, lambda: patch.check({"link/x.py": b"x"}, {"link/x.py"}, tree), "链接")
    patch.apply({"src/a.py": b"1\n2\n", "deep/er/n.txt": b"n\n"}, tree)
    assert (tree / "src/a.py").read_bytes() == b"1\r\n2\r\n", "保持原来的换行符"
    os.link(tree / "src/a.py", base / "另一份.py")  # 硬链接的另一端不能跟着变
    patch.apply({"src/a.py": b"new\n"}, tree)
    assert (base / "另一份.py").read_bytes() == b"1\r\n2\r\n" and len(list((tree / "src").iterdir())) == 1
    twice = CodePatch(files=[{"path": "./a"}, {"path": "a"}])
    raises(PatchError, lambda: patch.to_changes(twice), "两次")
    assert patch.load(patch.dump({"a": b"\0\xff", "b": None})) == {"a": b"\0\xff", "b": None}


def test_overlap(base: Path) -> None:
    assert ex._overlap({"docs"}, {"docs/a.md"}) and ex._overlap({"A.py"}, {"a.py"})
    assert not ex._overlap({"docs.md"}, {"docs/a.md"})


# ---------------------------------------------------------------- 对方回传文件


def _answer(files: list[dict], note: str = "好了") -> str:
    return json.dumps({"role": "coder", "files": files, "summary": note}, ensure_ascii=False)


ADD = {"path": "src/calc.py", "content": GOOD_ADD}


class Team:
    """甲发起，乙出借 codex。甲的执行器用假的本机模型。"""

    def __init__(self, base: Path, name: str, tasks: list[dict], replies: list) -> None:
        self.case = Case(base, name, tasks)
        self.replies, self.asked = list(replies), []

        async def run(model, system, user, **_):  # noqa: ANN001, ANN003, ANN202
            if "NO ACCESS" in user:
                return "NO ACCESS"
            assert _["isolated"]
            self.asked.append(user)
            reply = self.replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply

        self.party = Party("乙", run=run)
        self.party.share("乙")
        self.party["乙"].change_settings({"accept_code": True})

    def execute(self, confirm=lambda title, diff: True, **kwargs) -> str:  # noqa: ANN001, ANN003
        client = self.party["甲"].client
        return self.case.execute(team=remote_mod.list_team(client), client=client, confirm=confirm, **kwargs)

    def ready(self) -> "Team":
        models, roles = self.case.models()
        asyncio.run(ex.split_session(
            self.case.session, models=models, roles=roles, usage=Usage(), checks=[CHECK], setup=[],
            team=remote_mod.list_team(self.party["甲"].client)))
        assert self.case.approve()
        return self

    def close(self) -> None:
        self.party.close()


def _with(team: Team, body) -> None:  # noqa: ANN001
    try:
        body(team.ready())
    finally:
        team.close()


def test_member_returns_files(base: Path) -> None:
    def body(t: Team) -> None:
        seen: list[str] = []
        before = t.case.snapshot()
        assert t.execute(lambda title, diff: seen.append(diff) or True) == "done", t.case.result
        assert "+    return a + b" in seen[0]
        assert "return a - b" in t.asked[0] and "other.txt" not in t.asked[0]
        assert "由谁做：乙/codex" in t.case.result and t.case.snapshot() == before
        assert "由谁做：乙/codex" in (t.case.session / "tasks.md").read_text("utf-8")

    _with(Team(base, "files", [{**TASK1, "assignee": "乙/codex"}], [_answer([ADD])]), body)


def test_member_rework_and_bad_output(base: Path) -> None:
    replies = ["不是 JSON", _answer([ADD, {"path": "other.txt", "content": "x"}]), _answer([ADD])]

    def body(t: Team) -> None:
        assert t.execute() == "done", t.case.result
        assert "不是" not in t.asked[0] and "JSON" in t.asked[1] and "不允许改" in t.asked[2]

    _with(Team(base, "rework", [{**TASK1, "assignee": "乙/codex"}], replies), body)


def test_code_waits_for_human(base: Path) -> None:
    def body(t: Team) -> None:
        assert t.execute(None) == "waiting"  # 没有人在，不运行
        assert "等你看" in t.case.result
        checks = list((t.case.session / "execute").glob("T1-1.checks*"))
        assert not checks, "没看过之前不能运行检查命令"
        assert t.execute(lambda title, diff: True) == "done"
        assert len(t.asked) == 1, "续跑不能让对方再跑一次"

    _with(Team(base, "gate", [{**TASK1, "assignee": "乙/codex"}], [_answer([ADD])]), body)


def test_code_refused_by_human(base: Path) -> None:
    def body(t: Team) -> None:
        assert t.execute(lambda title, diff: False) == "blocked"
        assert "不同意" in t.case.result and len(t.asked) == 1, "不同意就停下，不再让对方跑"

    _with(Team(base, "refused", [{**TASK1, "assignee": "乙/codex"}], [_answer([ADD])] * 3), body)


def test_empty_input_is_not_a_terminal(base: Path) -> None:
    code = "import app.cli as c; print(c._at_terminal())"
    out = subprocess.run([sys.executable, "-c", code], stdin=subprocess.DEVNULL, capture_output=True,
                         encoding="utf-8", cwd=Path(__file__).resolve().parent.parent)
    assert out.stdout.strip() == "False", out.stdout + out.stderr


def test_approved_in_gui(base: Path) -> None:
    def body(t: Team) -> None:
        t.execute(None)
        pending = t.case.state["tasks"]["T1"]["pending"]
        (t.case.session / ex.CODE_APPROVALS).write_text(json.dumps({"T1": pending["sha256"]}))
        assert t.execute(None) == "done"

    _with(Team(base, "gui", [{**TASK1, "assignee": "乙/codex"}], [_answer([ADD])]), body)


def test_unknown_assignee_rejected(base: Path) -> None:
    case = Case(base, "unknown", [{**TASK1, "assignee": "没有的人/codex"}])
    raises(ex.ExecuteError, case.split, "不存在的成员")


def test_offline_member(base: Path) -> None:
    def body(t: Team) -> None:
        t.party["乙"].leave()
        wait(lambda: len(t.party["甲"].members) == 1)
        assert t.execute() == "blocked" and "不在线" in t.case.result

    _with(Team(base, "offline", [{**TASK1, "assignee": "乙/codex"}], []), body)


def test_local_writer_without_tools(base: Path) -> None:
    """只会输出文字的本机模型也能写代码，不需要确认，因为是自己的模型。"""
    case = Case(base, "plain", [TASK1]).ready()
    models, roles = case.models()
    models["c"].can_write = False
    models["c"].run = lambda user, cwd: json.loads(_answer([ADD]))
    assert asyncio.run(ex.execute_session(case.session, models=models, roles=roles, usage=Usage())) == "done"


# ---------------------------------------------------------------- 集群


# 几个测试同时跑，按目录找各自的替身
_WORK: dict[str, object] = {}


async def _dispatch(spec, system, user, *, cwd=None, **kwargs):  # noqa: ANN001, ANN003, ANN202
    fake = next(f for key, f in _WORK.items() if str(cwd).startswith(key))
    return await fake(spec, system, user, cwd=cwd, **kwargs)


_WRITER = ModelSpec(alias="w", family="fw", transport="cli", cli_command=(sys.executable,),
                    cli_write_command=(sys.executable,))
cluster.complete = _dispatch
cluster.build_models = lambda: {"w": _WRITER}


def _cluster(base: Path, name: str, tasks: list[dict], work):  # noqa: ANN001, ANN202
    """甲的仓库推到裸仓库，乙和丙各自克隆并登记工位。"""
    case = Case(base, name, tasks)
    bare = base / name / "远端.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(case.top), str(bare)], check=True)
    case.git("remote", "add", "origin", bare.as_uri())
    p = Party("乙", "丙")
    order: list[str] = []

    async def fake(spec, system, user, *, cwd=None, write=False, on_start=None, **_):  # noqa: ANN001, ANN003, ANN202
        assert write
        who = "乙" if "乙-仓库" in str(cwd) else "丙"
        order.append(who)
        await asyncio.to_thread(work, who, order.count(who), user, Path(cwd))
        return f"{who}做完了"

    _WORK[str(base)] = fake
    for who, alias in (("乙", "yi"), ("丙", "bing")):
        clone = base / name / f"{who}-仓库"
        subprocess.run(["git", "clone", "-q", bare.as_uri(), str(clone)], check=True)
        node = p[who]
        node.shared[alias] = node.shared["codex"].__class__(
            ("task",), "fw", workspace=cluster.Workspace(alias, str(clone), "w", checks=(CHECK,)))
        node.shared[alias].repo = cluster.remote_id(clone, "origin")
        node.shared[alias].state = "on"
        node.change_settings({"accept_task": True})
    wait(lambda: sum(len(m["agents"]) for m in p["甲"].members) == 2)

    def split() -> None:
        models, roles = case.models()
        asyncio.run(ex.split_session(
            case.session, models=models, roles=roles, usage=Usage(), checks=[CHECK], setup=[],
            team=remote_mod.list_team(p["甲"].client), remote="origin"))
        assert case.approve()

    def execute(confirm=lambda title, diff: True, **kwargs) -> str:  # noqa: ANN001, ANN003
        client = p["甲"].client
        return case.execute(team=remote_mod.list_team(client), client=client, confirm=confirm, **kwargs)

    return SimpleNamespace(case=case, party=p, split=split, execute=execute, order=order, bare=bare)


T_YI = {**TASK1, "assignee": "乙/yi"}
T_BING = {**BOTH, "assignee": "丙/bing"}


def test_cluster_parallel(base: Path) -> None:
    both = threading.Barrier(2, timeout=20)  # 两边同时在干活才能通过

    def work(who: str, n: int, user: str, cwd: Path) -> None:
        both.wait()
        if who == "乙":
            (cwd / "src/calc.py").write_text(GOOD_ADD, "utf-8")
            (cwd / "scratch.tmp").write_text("x")  # 多余的文件不会带过来
        else:
            (cwd / "src/说明 文档.md").write_text("# 文档\n", "utf-8")

    c = _cluster(base, "parallel", [T_YI, T_BING], work)
    try:
        c.split()
        before = c.case.snapshot()
        assert c.execute() == "done", c.case.result
        assert sorted(c.order) == ["丙", "乙"] and c.case.snapshot() == before
        names = c.case.git("diff", "--name-only", "-z", "main", c.case.state["branch"])
        assert set(filter(None, names.split("\0"))) == {"src/calc.py", "src/说明 文档.md"}
        branches = c.case.git("ls-remote", "--heads", "origin")
        assert branches.count("refs/heads/aidiscuss/") == 3
        assert "main" in branches and "会推送到" in (c.case.session / "tasks.md").read_text("utf-8")
        assert "只能看到" not in c.case.result
    finally:
        c.party.close()


def test_cluster_rework_same_place(base: Path) -> None:
    def work(who: str, n: int, user: str, cwd: Path) -> None:
        text = (cwd / "src/calc.py").read_text("utf-8")
        if n == 1:
            assert "return a - b" in text
            (cwd / "src/calc.py").write_text(GOOD_ADD + "# 半成品\n", "utf-8")
        else:
            assert "半成品" in text and "要删掉半成品" in user
            (cwd / "src/calc.py").write_text(GOOD_ADD, "utf-8")

    c = _cluster(base, "again", [T_YI], work)

    def review(n: int, user: str) -> dict:
        report = passing(user)
        if n == 1:
            report.update(verdict="changes", issues=[
                {"text": "要删掉半成品", "evidence": ["src/calc.py:3"], "severity": "blocking"}])
        return report

    c.case.review = review
    try:
        c.split()
        assert c.execute() == "done", c.case.result
        assert c.order == ["乙", "乙"] and c.party["乙"].used == 1, "返工不另占次数"
        assert "半成品" not in c.case.git("show", c.case.state["branch"] + ":src/calc.py")
    finally:
        c.party.close()


def test_no_hooks_before_human_looks(base: Path) -> None:
    def body(t: Team) -> None:
        marker = base / "钩子跑了"
        hook = t.case.top / ".git/hooks/post-index-change"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(f"#!/bin/sh\ntouch '{marker.as_posix()}'\n", "utf-8", newline="\n")
        hook.chmod(0o755)
        t.case.git("add", "-A")  # 确认钩子本身有效
        (t.case.top / "other.txt").touch()
        t.case.git("update-index", "--refresh")
        assert t.execute(None) == "waiting"
        marker.unlink(missing_ok=True)
        assert t.execute(None) == "waiting" and not marker.exists()

    _with(Team(base, "hooks", [{**TASK1, "assignee": "乙/codex"}], [_answer([ADD])]), body)


def test_rework_allowed_after_limit(base: Path) -> None:
    def work(who: str, n: int, user: str, cwd: Path) -> None:
        (cwd / "src/calc.py").write_text(GOOD_ADD + ("# 半成品\n" if n == 1 else ""), "utf-8")

    c = _cluster(base, "limit", [T_YI], work)
    c.party["乙"].limit = 1

    def review(n: int, user: str) -> dict:
        report = passing(user)
        if n == 1:
            report.update(verdict="changes", issues=[
                {"text": "删掉半成品", "evidence": ["src/calc.py:3"], "severity": "blocking"}])
        return report

    c.case.review = review
    try:
        c.split()
        assert c.execute() == "done", c.case.result
        assert c.party["乙"].used == 1
    finally:
        c.party.close()


def test_cluster_failure_falls_back(base: Path) -> None:
    def work(who: str, n: int, user: str, cwd: Path) -> None:
        raise LLMError("工位的模型坏了")

    c = _cluster(base, "fallback", [T_YI], work)
    try:
        c.split()
        assert c.execute() == "blocked" and "没能完成" in c.case.result
        assert c.execute(options={"fallback_local": True}) == "done", c.case.result
        assert "改由本机完成" in c.case.result and len(c.case.coder_calls) == 1
    finally:
        c.party.close()


def test_cluster_refuses_outside_changes(base: Path) -> None:
    def work(who: str, n: int, user: str, cwd: Path) -> None:
        (cwd / "src/calc.py").write_text(GOOD_ADD, "utf-8")
        (cwd / "other.txt").write_text("改了别的\n", "utf-8")

    c = _cluster(base, "outside", [T_YI], work)
    try:
        c.split()
        assert c.execute() == "blocked"
        assert "aidiscuss/" in c.case.git("ls-remote", "origin") and c.order == ["乙", "乙"]
        assert "不允许改" in c.party["乙"].incoming[0].detail
    finally:
        c.party.close()


def test_cluster_reuses_pushed_result(base: Path) -> None:
    """对方推送完、结果还没送到就断了：续跑直接取分支，不再让对方跑。"""
    def work(who: str, n: int, user: str, cwd: Path) -> None:
        (cwd / "src/calc.py").write_text(GOOD_ADD, "utf-8")

    c = _cluster(base, "pushed", [T_YI], work)
    real = ex.request

    class Boom(BaseException):
        pass

    async def lost(client, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        text = await real(client, *args, **kwargs)
        if client is c.party["甲"].client:
            raise Boom
        return text

    try:
        c.split()
        ex.request = lost
        try:
            c.execute()
        except Boom:
            pass
        ex.request = real
        assert c.case.state["status"] == "interrupted"
        assert c.execute() == "done", c.case.result
        assert c.order == ["乙"]
    finally:
        ex.request = real
        c.party.close()


def test_order_checks(base: Path) -> None:
    good = {"task": T_YI, "base": "a" * 40, "base_branch": "aidiscuss/x", "branch": "aidiscuss/x-T1"}
    cluster.check_order(cluster.TaskOrder(**good))
    for change in ({"base": "HEAD"}, {"branch": "main"}, {"branch": "aidiscuss/../main"},
                   {"branch": "aidiscuss/x --force"}, {"previous": "-x"},
                   {"task": {**T_YI, "files": [".github/workflows/a.yml"]}},
                   {"task": {**T_YI, "files": ["../x"]}}, {"task": {**T_YI, "files": []}}):
        raises(LLMError, lambda c=change: cluster.check_order(cluster.TaskOrder(**{**good, **c})))


def test_remote_id(base: Path) -> None:
    subprocess.run(["git", "init", "-q", str(base)], check=True)
    seen = set()
    for number, url in enumerate(("https://github.com/A/b.git", "git@github.com:a/B", "ssh://git@github.com/a/b/",
                                  "https://user:token@github.com/a/b.git", "https://github.com/a/c")):
        subprocess.run(["git", "-C", str(base), "remote", "add", f"r{number}", url], check=True)
        seen.add(cluster.remote_id(base, f"r{number}"))
    assert len(seen) == 2
    raises(gitops.GitError, lambda: cluster.remote_id(base, "--upload-pack=x"))


def test_remote_changes_refuse_links(base: Path) -> None:
    case = Case(base, "links", [TASK1])
    first = case.git("rev-parse", "HEAD").strip()
    blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=case.top, input=b"/etc/passwd",
                          capture_output=True, check=True).stdout.decode().strip()
    case.git("update-index", "--add", "--cacheinfo", f"120000,{blob},evil")
    case.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x")
    raises(gitops.GitError, lambda: gitops.remote_changes(case.top, first, "HEAD"), "普通文件")


def test_crash_after_commit(base: Path) -> None:
    case = Case(base, "crash", [TASK1]).ready()
    assert case.execute() == "done"
    state = case.state
    state.update(head=state["base"], committing="T1", status="running")
    state["tasks"]["T1"].update(status="running")
    (case.session / "execute_state.json").write_text(json.dumps(state), "utf-8")
    assert case.execute() == "done" and len(case.coder_calls) == 1


# ---------------------------------------------------------------- 素材


def _png(size: tuple[int, int], *, clear: bool = False, blank: bool = False) -> bytes:
    from PIL import Image, ImageDraw

    image = Image.new("RGBA", size, (0, 0, 0, 0) if clear else (20, 60, 120, 255))
    if not blank:
        ImageDraw.Draw(image).ellipse(
            (size[0] * 0.2, size[1] * 0.2, size[0] * 0.8, size[1] * 0.8), fill=(230, 180, 40, 255))
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


def _wav(seconds: float, volume: int = 9000) -> bytes:
    import array

    out = io.BytesIO()
    with wave.open(out, "wb") as sound:
        sound.setnchannels(1)
        sound.setsampwidth(2)
        sound.setframerate(8000)
        sound.writeframes(array.array("h", [volume if i // 20 % 2 else -volume for i in range(int(8000 * seconds))]))
    return out.getvalue()


ICON = {"id": "coin", "kind": "image", "prompt": "铜钱", "width": 128, "height": 128, "transparent": True,
        "target": "art/coin.png"}
SONG = {"id": "bgm", "kind": "audio", "prompt": "古琴", "seconds": 2, "target": "audio/bgm.wav"}


def _asset_session(base: Path, items: list[dict]) -> Path:
    session, repo = base / "素材会话", base / "项目"
    session.mkdir()
    (repo / "art").mkdir(parents=True)
    ex._write_json(session / "assets.json", {"title": "测试", "repo": str(repo), "style": "水墨", "items": items})
    assert assets.approve_assets(session, ask=lambda q: "yes")
    return session


def _producer(replies: list, seen: list):  # noqa: ANN202
    async def produce(generator, request, folder):  # noqa: ANN001, ANN202
        seen.append((generator.alias, request.prompt))
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f"raw-{len(seen)}{'.wav' if reply[:4] == b'RIFF' else '.png'}"
        target.write_bytes(reply)
        return target

    return produce


FAKE = {n: Generator(n, k, n, "command") for n, k in (("g1", "image"), ("g2", "image"), ("m1", "audio"))}


def test_assets_flow(base: Path) -> None:
    from PIL import Image

    session, seen = _asset_session(base, [ICON]), []
    # 坏文件 → 假透明 → 合格
    produce = _producer([b"not an image", _png((300, 300)), _png((300, 200), clear=True)], seen)
    assert asyncio.run(assets.make_assets(session, FAKE, produce=produce)) == "done"
    assert seen[0][1] == "水墨。铜钱" and "背景不是透明" in seen[2][1]
    row = assets.view(session)["items"][0]
    with Image.open(session / "assets" / row["files"][0]["name"]) as image:
        assert image.size == (128, 128) and image.mode == "RGBA" and image.getpixel((0, 0))[3] == 0
    assert asyncio.run(assets.make_assets(session, FAKE, produce=produce)) == "done" and len(seen) == 3
    assert assets.export_assets(session) == ["还没有选中任何素材"]
    assets.choose(session, "coin", row["files"][0]["name"])
    target = base / "项目/art/coin.png"
    target.write_bytes(b"mine")
    assert "没有覆盖" in assets.export_assets(session)[0] and target.read_bytes() == b"mine"
    assert "已复制" in assets.export_assets(session, overwrite=True)[0]
    # 按意见重做，旧的不再列出
    redo = _producer([_png((200, 200), clear=True)], seen)
    asyncio.run(assets.make_assets(session, FAKE, produce=redo, only="coin", note="颜色亮一点"))
    assert "颜色亮一点" in seen[-1][1]
    again = assets.view(session)["items"][0]
    assert len(again["files"]) == 1 and not again["chosen"]
    # 重做失败时保留原来的
    broken = _producer([LLMError("坏了")] * 3, seen)
    assert asyncio.run(assets.make_assets(session, FAKE, produce=broken, only="coin")) == "attention"
    assert assets.view(session)["items"][0]["files"] == again["files"]


def test_assets_switch_generator_and_audio(base: Path) -> None:
    session, seen = _asset_session(base, [ICON, SONG]), []
    good = _png((256, 256), clear=True)

    async def produce(generator, request, folder):  # noqa: ANN001, ANN202
        if generator.alias == "g2":
            raise LLMError("连不上")
        data = _wav(2) if generator.alias == "m1" else good
        return await _producer([data], seen)(generator, request, folder)

    assert asyncio.run(assets.make_assets(session, FAKE, prefer="g2", produce=produce)) == "done"
    rows = {r["id"]: r for r in assets.view(session)["items"]}
    assert rows["coin"]["files"][0]["by"] == "g1" and rows["bgm"]["files"][0]["remark"] == ""


def test_audio_and_image_checks(base: Path) -> None:
    raw, out = base / "a.wav", base / "o.wav"
    song = assets.AssetItem(**SONG)
    for data, text in ((_wav(2, 0), "没有声音"), (b"RIFFxxxx", "打不开"), (_wav(0.01), "空的")):
        raw.write_bytes(data)
        raises(assets.AssetError, lambda: assets.finish_audio(raw, song, out), text)
    raw.write_bytes(_wav(5, 32767))
    remark = assets.finish_audio(raw, song, out)
    assert "爆音" in remark and "时长" in remark
    image = base / "i.png"
    image.write_bytes(_png((100, 100), blank=True))
    plain = assets.AssetItem(**{**ICON, "transparent": False})
    raises(assets.AssetError, lambda: assets.finish_image(image, plain, base / "o.png"), "空白")
    image.write_bytes(_png((900, 300)))
    assert "裁切" in assets.finish_image(image, plain, base / "o.jpg")


def test_asset_plan_rules(base: Path) -> None:
    def problems(**change) -> str:  # noqa: ANN003
        plan = assets.AssetPlan(items=[{**ICON, **change}])
        return "\n".join(assets.validate_assets(plan, {"image"}))

    assert problems() == ""
    for change, text in (({"target": "../x.png"}, "不合法"), ({"target": "a.exe"}, "结尾"), ({"width": 9}, "尺寸"),
                         ({"kind": "audio"}, "没有可用"), ({"id": "a b"}, "编号"), ({"variants": 9}, "备选"),
                         ({"target": ".git/x.png"}, "自动执行"), ({"prompt": ""}, "描述")):
        assert text in problems(**change), change


def test_unapproved_assets(base: Path) -> None:
    session = _asset_session(base, [ICON])
    data = ex._read_json(session / "assets.json")
    data["style"] = "改了"
    ex._write_json(session / "assets.json", data)
    raises(ex.ExecuteError, lambda: asyncio.run(assets.make_assets(session, FAKE)), "确认")
    raises(ex.ExecuteError, lambda: assets.approve_assets(session, ask=None), "没有打开")


def test_command_generator(base: Path) -> None:
    script = base / "gen.py"
    script.write_text("import sys\nopen(sys.argv[2],'wb').write(open(sys.argv[1],'rb').read()+sys.argv[3].encode())\n")
    item = Generator("x", "audio", "x", "command", suffix=".wav",
                     command=(sys.executable, str(script), "{prompt_file}", "{out}", "{prompt}"))
    evil = 'a" & calc {out} $(x)'
    path = asyncio.run(generate(item, Request(evil), base / "out"))
    assert path.read_bytes().decode() == evil * 2, "描述原样传入，不会被解释"
    for bad in (["cmd", "/c", "{prompt}", "{out}"], ["python", "-c", "{prompt}", "{out}"],
                ["python", "x.py", "--text={prompt}", "{out}"], ["{prompt}", "{out}"], ["run.bat", "{prompt}", "{out}"]):
        row = {"name": "a", "kind": "audio", "command": bad}
        raises(ValueError, lambda r=row: generators._from_config(r, base), "prompt_file")
    for row, text in (({"name": "A!", "kind": "audio", "command": ["x", "{out}"]}, "name"),
                      ({"name": "a", "kind": "audio", "command": ["x"]}, "{out}"),
                      ({"name": "a", "kind": "video", "command": ["x", "{out}"]}, "kind"),
                      ({"name": "a", "kind": "image", "comfyui": "http://x", "workflow": "no.json"}, "工作流")):
        raises(ValueError, lambda r=row: generators._from_config(r, base), text)


class _Server:
    """假的本机服务，按路径返回固定内容。"""

    def __init__(self, routes) -> None:  # noqa: ANN001
        self.bodies: list = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:  # noqa: ANN002
                pass

            def _do(self) -> None:
                size = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(size) or b"null")
                outer.bodies.append((self.path, body))
                reply = routes(self.path, body)
                data = reply if isinstance(reply, bytes) else json.dumps(reply).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = _do

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


def test_comfyui(base: Path) -> None:
    polls: list = []

    def routes(path: str, body):  # noqa: ANN001, ANN202
        if path == "/prompt":
            return {"prompt_id": "p1"}
        if path.startswith("/history"):
            polls.append(1)
            done = {"p1": {"outputs": {"9": {"images": [
                {"filename": "预览.png", "type": "temp"}, {"filename": "a.png", "subfolder": "s", "type": "output"}]}}}}
            return done if len(polls) > 1 else {}
        return _png((64, 64)) if "filename=a.png" in path else {}

    server = _Server(routes)
    flow = base / "flow.json"
    flow.write_text(json.dumps({"1": {"inputs": {"text": "好看，{prompt}", "width": "{width}", "s": "{seed}"}}}), "utf-8")
    item = Generator("sd", "image", "sd", "comfyui", url=server.url, workflow=str(flow))
    path = asyncio.run(generate(item, Request('竹"林', 640, 480, seed=7), base / "out"))
    assert path.read_bytes()[:4] == b"\x89PNG"
    assert server.bodies[0][1]["prompt"]["1"]["inputs"] == {"text": '好看，竹"林', "width": 640, "s": 7}
    assert fill_workflow("{unknown}", {}) == "{unknown}"
    assert native_size(640, 480, 0) == (640, 480)
    assert native_size(256, 256, 1024) == (1024, 1024)
    for size in ((1920, 1080), (300, 900), (4096, 16)):  # 面积接近 1024×1024，边长是 64 的倍数
        w, h = native_size(*size, 1024)
        assert w % 64 == h % 64 == 0 and 0.85 < w * h / 1024**2 < 1.15, (size, w, h)


def test_shared_generator(base: Path) -> None:
    script = base / "gen.py"
    data = base / "x.png"
    data.write_bytes(_png((1200, 1200)) + os.urandom(1_500_000))  # 超过一块，验证分块传输
    script.write_text(f"import shutil,sys\nshutil.copy(r'{data}', sys.argv[1])\n", "utf-8")
    with_gen = Party("乙")
    try:
        node = with_gen["乙"]
        node.shared["sd"] = node.shared["codex"].__class__(("image",), "sd", generator=Generator(
            "sd", "image", "sd", "command", command=(sys.executable, str(script), "{out}"), suffix=".png"))
        node.set_shared("sd", True)
        node.change_settings({"accept_asset": True})
        client = with_gen["甲"].client
        wait(lambda: remote_mod.remote_generators(client))
        found = remote_mod.remote_generators(client)
        assert list(found) == ["乙/sd"]
        remote_mod._client = client
        path = asyncio.run(generate(found["乙/sd"], Request("竹林"), base))
        assert path.read_bytes() == data.read_bytes()
        wait(lambda: not with_gen["甲"].server.room.jobs)  # 取完就清掉
    finally:
        remote_mod._client = None
        with_gen.close()


def test_shared_codex_refuses_paths(base: Path) -> None:
    for text in ("参考 C:/Users/a/b", r"\\server\x", "~/secret", "看 /etc/x", "a.PNG 那张", "file:x", "../x"):
        assert generators._mentions_path(text), text
    for text in ("一枚 1/2 圆的铜钱，红/黄配色", "夜晚的竹林，16:9", "and/or style. soft light"):
        assert not generators._mentions_path(text), text
    raises(LLMError, lambda: Request.parse('{"prompt":"x","width":99999}'), "尺寸")
    raises(LLMError, lambda: Request.parse("[]"), "格式")


# ---------------------------------------------------------------- 本地文字模型、设置


def test_local_text_model(base: Path) -> None:
    server = _Server(lambda path, body: {"message": {"content": '{"ok": true}'}})
    spec = ModelSpec(alias="local", family="qwen", transport="api", provider="ollama", model="qwen3:8b",
                     base_url=server.url + "/api/chat", context_tokens=6000, max_tokens=1000)
    assert spec.ready and spec.can_isolate and not spec.can_write
    assert asyncio.run(complete(spec, "系统", "你好")) == '{"ok": true}'
    assert server.bodies[0][1]["options"]["num_ctx"] == 6000
    raises(LLMError, lambda: asyncio.run(complete(spec, "", "字" * 5500)), "LOCAL_CONTEXT")
    assert len(server.bodies) == 1, "放不下就不发，免得被悄悄截断"
    os.environ.update(LOCAL_MODEL="qwen2.5:0.5b, org/Llama-3.1-8B", LOCAL_BASE_URL="http://127.0.0.1:1234/v1")
    try:
        specs = local_specs()
        assert {a: (s.family, s.provider) for a, s in specs.items()} == {
            "local": ("qwen", "openai_compat"), "local2": ("llama", "openai_compat")}
        assert specs["local"].base_url.endswith("/v1/chat/completions")
    finally:
        del os.environ["LOCAL_MODEL"], os.environ["LOCAL_BASE_URL"]


def test_settings(base: Path) -> None:
    assert not any(settings.load(base).values()), "默认全部关闭"
    settings.save({"approve": True}, base)
    assert settings.enabled("approve", base)
    raises(ValueError, lambda: settings.save({"nope": True}, base))
    raises(ValueError, lambda: settings.save({"approve": 1}, base))
    (base / "settings.json").write_text("坏的", "utf-8")
    assert not any(settings.load(base).values())


def test_auto_approve_needs_setting(base: Path) -> None:
    case = Case(base, "auto", [TASK1])
    case.split()
    raises(ex.ExecuteError, lambda: ex.approve_session(case.session, ask=None), "没有打开")


def test_approve_command_follows_setting(base: Path) -> None:
    """没有终端时，approve 只有在用户打开了自动确认后才能用。"""
    case, home = Case(base, "cli", [TASK1]), base / "home"
    case.split()

    def approve() -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "app.cli", "approve", "--session", str(case.session)], cwd=ex_test.ROOT,
            env={**os.environ, "AIDISCUSS_RUNTIME": str(home), "NO_COLOR": "1"}, encoding="utf-8",
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)

    done = approve()
    assert done.returncode == 2 and not (case.session / ex.APPROVAL_FILE).exists(), done.stdout
    settings.save({"approve": True}, home)
    done = approve()
    assert done.returncode == 0 and "自动确认" in done.stdout, done.stdout
    saved = json.loads((case.session / ex.APPROVAL_FILE).read_text("utf-8"))
    assert saved["by"] == "无人值守设置"


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    run_tests({n: f for n, f in globals().items() if n.startswith("test_") and callable(f)})
