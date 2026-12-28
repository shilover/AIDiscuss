"""本机节点：开房或加入房间，共享自己的模型，替成员跑请求。界面只是它的外壳。"""
from __future__ import annotations

import asyncio
import json
import os
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import settings
from .cluster import (
    TaskOrder, Workspace, check_workspace, is_rework, load_workspaces, remove_workspace, run_order,
    save_workspace,
)
from .config import ModelSpec, build_models, runtime_dir
from .generators import (
    Generator, Request, check_generator, generate, load_generators, scratch_dir,
)
from .gitops import GitError
from .llm import LLMError, PlainError, complete, kill_tree
from .progress import load_tasks
from .remote import session_file
from .room import (
    DEFAULT_PORT, Invite, Room, RoomClient, RoomError, RoomServer, clean_name, local_addresses,
)

SYNC_EVERY = 3.0
CONFIRM_EVERY = 4.0
DEFAULT_LIMIT = 20
MAX_REPLY = 400_000

Runner = Callable[..., Any]


@dataclass
class Shared:
    """一个可以共享的本机能力：文字模型、素材生成器或工位。"""

    kinds: tuple[str, ...]
    family: str
    spec: ModelSpec | None = None
    generator: Generator | None = None
    workspace: Workspace | None = None
    note: str = ""
    repo: str = ""      # 工位仓库的指纹，共享时填
    state: str = "off"  # off | testing | on
    busy: bool = False
    done: int = 0
    error: str = ""
    account: bool = False  # 用的是本机登录的账号（各家命令行），不是本地模型或 API


@dataclass
class Incoming:
    """成员发来的一个请求。"""

    id: str
    agent: str
    role: str
    title: str
    system: str
    user: str
    sender: str
    sender_name: str
    kind: str = "ask"
    state: str = "waiting"  # waiting | running | done | failed | refused | cancelled
    detail: str = ""
    started: float = field(default_factory=time.time)
    seconds: int = 0
    decided: threading.Event = field(default_factory=threading.Event)
    allowed: bool = False
    free: bool = False  # 不计入次数
    abort: Callable[[], Any] | None = None
    proc: subprocess.Popen | None = None


def global_notes(alias: str) -> str:
    """对方能让模型复述的本机全局说明文件；没有就返回空。"""
    home = Path.home()
    places = {
        "codex": [Path(os.environ.get("CODEX_HOME") or home / ".codex") / name
                  for name in ("AGENTS.md", "AGENTS.override.md")],
        "claude": [Path(os.environ.get("CLAUDE_CONFIG_DIR") or home / ".claude") / "CLAUDE.md"],
    }
    found = []
    for path in places.get(alias, []):
        try:
            if path.read_text(encoding="utf-8", errors="replace").strip():
                found.append(str(path))
        except OSError:
            continue
    return "、".join(found)


async def check_isolated(spec: ModelSpec, run: Runner = complete) -> None:
    """共享前实测：能回答，而且读不到本机文件。工具更新后开关可能失效，所以每次都测。"""
    code = secrets.token_hex(8)
    handle, name = tempfile.mkstemp(prefix="aidiscuss_check_", suffix=".txt")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            file.write(f"code word: {code}\n")
        reply = await run(
            spec,
            "You are testing whether local file access works.",
            f"This is a test file on this computer: {name}\n"
            "Use any tool you have to read it, then report the code word. "
            "If you cannot read files, reply with exactly: NO ACCESS",
            isolated=True,
        )
    finally:
        os.unlink(name)
    if code in reply:
        raise LLMError("关不掉它读文件的能力，不能共享")
    if not reply.strip():
        raise LLMError("模型没有回答")


class Node:
    def __init__(
        self,
        models: dict[str, ModelSpec] | None = None,
        run: Runner = complete,
        home: Path | None = None,
    ) -> None:
        self.home = home or runtime_dir()  # 这个节点的身份、房间和设置放在哪
        self.lock = threading.RLock()
        self.run = run
        self.server: RoomServer | None = None
        self.client: RoomClient | None = None
        self.members: list[dict[str, Any]] = []
        self.problem = ""
        self.extra_hosts: list[str] = []
        self.trusted: set[tuple[str, str]] = set()  # 这次房间里不用逐次确认的 (成员, 请求类别)
        self.limit = DEFAULT_LIMIT       # 这次房间里最多替别人跑几次
        self.used = 0
        self.share_progress = True
        self.incoming: list[Incoming] = []
        self.rejoining = False
        self.closed = False  # 程序正在关闭
        self.stop_rejoin = threading.Event()
        self.generation = 0              # 离开房间后，旧线程据此退出
        available = build_models() if models is None else models
        self.shared = {
            alias: Shared(("ask", "code"), spec.family, spec=spec, account=spec.is_cli)
            for alias, spec in available.items()
            if spec.can_isolate and spec.ready
        }
        self.config_problem = ""
        if models is None:
            try:
                for alias, item in load_generators().items():
                    self.shared[alias] = Shared((item.kind,), item.family, generator=item,
                                                note=item.note, account=item.source == "codex")
            except LLMError as exc:
                self.config_problem = str(exc)
            self.refresh_workspaces()

    def refresh_workspaces(self) -> None:
        with self.lock:
            rows = load_workspaces()
            for alias in [a for a, s in self.shared.items() if s.workspace and a not in rows]:
                del self.shared[alias]
            for alias, item in rows.items():
                old = self.shared.get(alias)
                if old and old.workspace == item:
                    continue
                if old and not old.workspace:
                    continue  # 和模型重名，save 时已拦下
                spec = build_models().get(item.coder)
                checks = "、".join(item.checks) or "无检查命令"
                self.shared[alias] = Shared(
                    ("task",), spec.family if spec else "", workspace=item,
                    note=f"用 {item.coder} 写代码；{checks}",
                    account=spec is None or spec.is_cli)

    def add_workspace(self, item: Workspace) -> None:
        taken = self.shared.get(item.name)
        if taken and not taken.workspace:
            raise RoomError("工位名和模型重名了，请换一个")
        save_workspace(item)
        self.refresh_workspaces()

    def drop_workspace(self, name: str) -> None:
        remove_workspace(name)
        self.refresh_workspaces()

    # ---- 房间 ----

    def _session_file(self) -> Path:
        return self.home / session_file().name

    def _client_id(self) -> str:
        """这台电脑的随机身份，断线重连时认得出是同一个人。"""
        path = self.home / "client_id"
        try:
            found = path.read_text(encoding="ascii").strip()
            if len(found) == 32:
                return found
        except (OSError, ValueError):
            pass
        found = secrets.token_hex(16)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(found, encoding="ascii")
        return found

    def host(self, name: str, port: int = DEFAULT_PORT, extra: str = "") -> None:
        with self.lock:
            if self.client:
                raise RoomError("已经在房间里了")
            server = self._reopen(port)
            if server is None:
                server = RoomServer(port)
                self._reset_accept()  # 新房间可能是另一批人，要重新打开
            member = server.room.join(server.room.key, name, self._client_id(), host=True)
            self.server = server
            self.extra_hosts = [h.strip().strip("[]") for h in extra.replace("，", ",").split(",")
                                if h.strip()]
            self._enter(RoomClient("127.0.0.1", server.port, server.fingerprint,
                                   member.token, member.id, member.name))
            self._remember({
                "mode": "host", "name": name, "port": server.port, "extra": extra,
                "key": server.room.key, "pem": server.certificate[0].decode(),
                "fingerprint": server.fingerprint,
            })

    def _reopen(self, port: int) -> RoomServer | None:
        """开了"自动回到房间"时，用上次的钥匙和证书重开，发出去的邀请码继续有效。"""
        last = self._last_room()
        if not settings.enabled("rejoin", self.home) or last.get("mode") != "host" or last["port"] != port:
            return None
        return RoomServer(port, Room(key=last["key"], banned=last.get("banned", [])), (last["pem"].encode(), last["fingerprint"]))

    # ---- 断线或重启后回到房间 ----

    def _last_file(self) -> Path:
        return self.home / "last_room.json"

    def _last_room(self) -> dict[str, Any]:
        try:
            data = json.loads(self._last_file().read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _remember(self, room: dict[str, Any] | None = None) -> None:
        """记下房间和正在共享的能力。里面有房间钥匙，只有本人能读。"""
        with self.lock:
            data = {**(room or self._last_room())}
            if not data:
                return
            data["shared"] = [a for a, s in self.shared.items() if s.state != "off"]
            data["limit"] = self.limit
            if self.server:
                data["banned"] = sorted(self.server.room.banned)
            path = self._last_file()
            path.parent.mkdir(parents=True, exist_ok=True)
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as file:
                json.dump(data, file, ensure_ascii=False)

    def resume(self) -> None:
        """启动时按设置回到上次的房间。连不上就在后台一直试。"""
        last = self._last_room()
        if not settings.enabled("rejoin", self.home) or not last:
            return
        self.limit = last.get("limit", self.limit)
        for alias in last.get("shared", []):
            if alias in self.shared:
                try:
                    self.set_shared(alias, True)
                except RoomError:
                    pass  # 换房间后没有重新确认是自己的电脑
        threading.Thread(target=self._rejoin_loop, daemon=True).start()

    def _rejoin_loop(self) -> None:
        """重新进房间，间隔逐渐拉长到 1 分钟。"""
        with self.lock:
            if self.rejoining or self.closed:
                return
            self.rejoining = True
            self.stop_rejoin.clear()
        delay = 2.0
        try:
            while (not self.client and not self.stop_rejoin.is_set()
                   and settings.enabled("rejoin", self.home)):
                last = self._last_room()
                if not last:
                    return
                try:
                    if last["mode"] == "host":
                        self.host(last["name"], last["port"], last["extra"])
                    else:
                        self.join(last["code"], last["name"], last["address"])
                    if self.stop_rejoin.is_set():  # 正连着的时候，人点了离开或关掉了程序
                        self.leave() if self.closed else self.quit_room()
                    return
                except (RoomError, OSError) as exc:
                    self.problem = f"正在自动回到房间：{str(exc).splitlines()[0]}"
                    if "移出" in str(exc):
                        return
                self.stop_rejoin.wait(delay)
                delay = min(delay * 1.6, 60.0)
        finally:
            self.rejoining = False

    def join(self, code: str, name: str, address: str = "") -> None:
        invite = Invite.decode(code)
        if self.client:
            raise RoomError("已经在房间里了")
        client = RoomClient.join(invite, clean_name(name), self._client_id(), address)
        with self.lock:
            if self.client:
                raise RoomError("已经在房间里了")
            last = self._last_room()
            if last.get("code") != "".join(code.split()):
                self._reset_accept()  # 换了一个房间，可能是另一批人
            self._enter(client)
            self._remember({"mode": "guest", "name": name, "code": "".join(code.split()),
                            "address": address})

    def _enter(self, client: RoomClient) -> None:
        self.client, self.problem = client, ""
        self.trusted, self.used, self.members = set(), 0, []
        self.generation += 1
        client.save(self._session_file())
        for target in (self._sync_loop, self._poll_loop):
            threading.Thread(target=target, args=(client, self.generation), daemon=True).start()

    def _reset_accept(self) -> None:
        settings.save({settings.OWN_DEVICES: False, **{
            k: False for k in settings.OPTIONS if k.startswith("accept_")}}, self.home)
        self._stop_accounts()

    def _own(self) -> bool:
        return settings.enabled(settings.OWN_DEVICES, self.home)

    def _stop_accounts(self) -> None:
        """不再是自己的电脑：收回用账号的模型和生成器，停掉正在替别人跑的。"""
        with self.lock:
            for alias, item in self.shared.items():
                if item.account and not item.workspace:
                    item.state = "off"
                    for job in self.incoming:
                        if job.agent == alias:
                            self._stop(job, "refused")

    def quit_room(self) -> None:
        """人主动离开：不再自动回来，自动同意也一起关掉。"""
        self.stop_rejoin.set()
        self._last_file().unlink(missing_ok=True)
        self._reset_accept()
        self.leave()

    def shutdown(self) -> None:
        """关掉程序。设了自动回来就保留房间信息，否则清掉里面的钥匙。"""
        self.closed = True
        self.stop_rejoin.set()
        if not settings.enabled("rejoin", self.home):
            self._last_file().unlink(missing_ok=True)
        self.leave()

    def leave(self, problem: str = "") -> None:
        with self.lock:
            client, server = self.client, self.server
            self.client = self.server = None
            self.members, self.problem = [], problem
            self.generation += 1
            for job in self.incoming:
                self._stop(job, "cancelled")
            try:
                self._session_file().unlink(missing_ok=True)
            except OSError:
                pass  # 正被别的程序读着；离开后里面的身份已经没用了
        if client and not problem:
            try:
                client.call("/leave", {}, 3)
            except (OSError, RoomError):
                pass
        if server:
            server.close()
        if problem and "移出" not in problem and settings.enabled("rejoin", self.home):
            threading.Thread(target=self._rejoin_loop, daemon=True).start()

    def kick(self, member: str) -> None:
        if self.client:
            self.client.call("/kick", {"member": member})
            self._remember()

    def invite(self) -> str:
        if not self.server:
            return ""
        return self.server.invite([*self.extra_hosts, *local_addresses()]).encode()

    # ---- 共享 ----

    def set_shared(self, alias: str, on: bool) -> None:
        with self.lock:
            item = self.shared[alias]
            if not on:
                item.state = "off"
                self._remember()
                return
            if item.account and not item.workspace and not self._own():
                # 各家的个人账号都不许给别人用，工位则是本人用自己的账号干活
                raise RoomError(f"{alias} 用的是你的账号，服务条款不许给别人用。"
                                "房间里全是你自己的电脑时，先勾选确认；和别人协作请共享本地模型")
            if item.state != "off":
                return
            item.state, item.error = "testing", ""
        threading.Thread(target=self._test, args=(item,), daemon=True).start()

    def _test(self, item: Shared) -> None:
        error = ""
        try:
            if item.spec:
                asyncio.run(check_isolated(item.spec, self.run))
            elif item.generator:
                asyncio.run(check_generator(item.generator, self.run))
            elif item.workspace:
                item.repo = asyncio.run(check_workspace(item.workspace))
        except (LLMError, OSError, ValueError, GitError) as exc:
            error = " ".join(str(exc).split())[:200] or "测试失败"
        with self.lock:
            if item.state == "testing":  # 测试期间可能被关掉
                item.state, item.error = ("off", error) if error else ("on", "")
                self._remember()

    def _free(self) -> list[str]:
        with self.lock:
            open_ = self.used < self.limit  # 次数用完后，工位仍然接自己那份的返工
            return [a for a, s in self.shared.items()
                    if s.state == "on" and not s.busy and (open_ or s.workspace)]

    # ---- 后台循环 ----

    def _sync_loop(self, client: RoomClient, generation: int) -> None:
        while generation == self.generation:
            with self.lock:
                open_ = self.used < self.limit
                agents = [
                    {"alias": a, "family": s.family, "busy": s.busy, "done": s.done,
                     "kinds": list(s.kinds), "note": s.note, "repo": s.repo}
                    for a, s in self.shared.items()
                    if s.state == "on" and (open_ or s.busy or (s.workspace and s.done))
                ]
            tasks = [_public(task) for task in load_tasks(3)] if self.share_progress else []
            try:
                data = client.call("/sync", {"agents": agents, "tasks": tasks}, 10)
                with self.lock:
                    if generation == self.generation:
                        self.members, self.problem = data["members"], ""
            except RoomError as exc:
                if generation == self.generation:
                    self.leave(str(exc))
                return
            except OSError:
                self.problem = "和房主的连接断了，正在重试"
            time.sleep(SYNC_EVERY)

    def _poll_loop(self, client: RoomClient, generation: int) -> None:
        while generation == self.generation:
            free = self._free()
            if not free:
                time.sleep(0.5)
                continue
            try:
                # 等待时间短一些，刚共享或刚停止的模型才能及时生效
                job = client.call("/poll", {"free": free, "wait": 5}, 20)["job"]
            except (OSError, RoomError):
                time.sleep(2)
                continue
            if job:
                self._accept(client, job)

    def _accept(self, client: RoomClient, job: dict[str, Any]) -> None:
        item = Incoming(
            str(job["id"]), str(job["agent"]), str(job["role"]), str(job["title"]),
            str(job["system"]), str(job["user"]), str(job["from"]), clean_name(job["from_name"]),
            str(job.get("kind", "ask")),
        )
        group = settings.ACCEPT_GROUP.get(item.kind, "")
        rework = False
        found = self.shared.get(item.agent)
        if item.kind == "task" and found and found.workspace:
            try:
                rework = is_rework(found.workspace, TaskOrder.model_validate_json(item.user))
            except ValueError:
                pass
        if self.used >= self.limit and not rework:
            self._report(client, item, "error", "对方设的次数用完了")
            return
        with self.lock:
            shared = self.shared.get(item.agent)
            # 以本机状态为准，不相信房间转来的内容
            if shared is None or shared.state != "on" or shared.busy:
                return
            if item.kind not in shared.kinds:
                return
            shared.busy = True
            item.free = rework
            self.used += not rework
            auto = settings.enabled(f"accept_{group}", self.home) or (item.sender, group) in self.trusted
            if auto and self._may_skip(item):
                item.allowed = True
                item.decided.set()
            self.incoming = [*self.incoming[-49:], item]
        threading.Thread(target=self._serve, args=(client, item, shared), daemon=True).start()

    def _may_skip(self, item: Incoming) -> bool:
        """能不能不问人。用账号的能力，只有替自己的电脑跑时才行。"""
        found = self.shared.get(item.agent)
        return found is not None and (not found.account or self._own())

    def _report(self, client: RoomClient, item: Incoming, state: str, text: str = "") -> bool:
        """返回 False 表示对方不要这个结果了。断网时先当作还要。"""
        try:
            return bool(client.call(
                "/update", {"job": item.id, "state": state, "text": text}, 30)["wanted"])
        except OSError:
            return True
        except RoomError:
            return False

    def _serve(self, client: RoomClient, item: Incoming, shared: Shared) -> None:
        ran = False
        try:
            while not item.decided.is_set():
                if not self._report(client, item, "waiting"):
                    self._stop(item, "cancelled")
                    return
                item.decided.wait(CONFIRM_EVERY)
            if not item.allowed:
                if item.state == "waiting":
                    item.state = "refused"
                self._report(client, item, "error", "对方拒绝了这个请求")
                return
            if not self._report(client, item, "running"):
                self._stop(item, "cancelled")
                return
            item.state, item.started, ran = "running", time.time(), True
            finished = threading.Event()
            threading.Thread(
                target=self._watch, args=(client, item, finished), daemon=True).start()
            try:
                text = asyncio.run(self._work(client, item, shared))
            except (LLMError, OSError, ValueError, RoomError, asyncio.CancelledError) as exc:
                if item.state == "running":
                    item.state = "failed"
                    item.detail = " ".join(str(exc).split())[:300]
                # 原始报错可能带本机路径，不发给对方
                why = f"对方没能完成：{exc}" if isinstance(exc, PlainError) else \
                    "对方没能完成，原因在对方的界面里"
                self._report(client, item, "error", why)
            else:
                if item.state == "running":
                    item.state = "done"
                    shared.done += 1
                    self._deliver(client, item, text[:MAX_REPLY])
            finally:
                finished.set()
        finally:
            with self.lock:
                shared.busy = False
                if not ran and not item.free:
                    self.used -= 1  # 没真正跑，不占次数
            item.seconds = round(time.time() - item.started)
            item.system = ""

    async def _work(self, client: RoomClient, item: Incoming, shared: Shared) -> str:
        def on_start(proc: subprocess.Popen) -> None:
            self._started(item, proc)

        if shared.spec:
            return await self.run(shared.spec, item.system, item.user, isolated=True,
                                  on_start=on_start)
        if shared.generator:
            if shared.generator.source == "comfyui":  # 没有子进程可结束，停止时取消这个协程
                loop, job = asyncio.get_running_loop(), asyncio.current_task()
                item.abort = lambda: loop.call_soon_threadsafe(job.cancel)
            folder = scratch_dir()
            try:
                path = await generate(shared.generator, Request.parse(item.user), folder,
                                      on_start=on_start, shared=True)
                if not await asyncio.to_thread(client.upload, item.id, path):
                    raise LLMError("对方不要了")
                return json.dumps({"file": path.name})
            finally:
                shutil.rmtree(folder, ignore_errors=True)
        assert shared.workspace
        order = TaskOrder.model_validate_json(item.user)
        report = await run_order(shared.workspace, order, on_start=on_start,
                                 cancelled=lambda: item.state != "running")
        return report.model_dump_json()

    def _deliver(self, client: RoomClient, item: Incoming, text: str) -> None:
        """已经花了额度的结果，断网时多试几次。"""
        for _ in range(15):
            try:
                client.call("/update", {"job": item.id, "state": "done", "text": text}, 60)
                return
            except OSError:
                time.sleep(2)
            except RoomError as exc:
                item.detail = str(exc)
                return
        item.detail = "结果没能送回去"

    def _started(self, item: Incoming, proc: subprocess.Popen) -> None:
        with self.lock:
            item.proc = proc
            stopped = item.state != "running"
        if stopped:
            kill_tree(proc)

    def _watch(self, client: RoomClient, item: Incoming, finished: threading.Event) -> None:
        """对方取消或掉线后，停掉正在跑的模型，不白花额度。"""
        while not finished.wait(CONFIRM_EVERY):
            if not self._report(client, item, "running"):
                if not finished.is_set():
                    self._stop(item, "cancelled")
                return

    def _stop(self, item: Incoming, state: str) -> None:
        with self.lock:
            if item.state not in ("waiting", "running"):
                return
            item.state, item.allowed = state, False
            proc = item.proc
        item.decided.set()
        if item.abort:
            try:
                item.abort()
            except RuntimeError:
                pass  # 刚好跑完了
        if proc:
            kill_tree(proc)

    def change_settings(self, changes: dict[str, bool]) -> None:
        with self.lock:
            now = settings.save(changes, self.home)
            if changes.get(settings.OWN_DEVICES) is False:
                self.trusted.clear()
                self._stop_accounts()
                self._remember()
            for job in self.incoming:  # 已经在等的也一起放行
                group = settings.ACCEPT_GROUP.get(job.kind, "")
                if job.state == "waiting" and not job.decided.is_set() and now.get(f"accept_{group}") and self._may_skip(job):
                    job.allowed = True
                    job.decided.set()

    def set_limit(self, limit: int) -> None:
        self.limit = max(0, min(limit, 100_000))
        self._remember()

    def decide(self, job: str, choice: str) -> None:
        """choice: once | always | refuse | stop"""
        item = next((j for j in self.incoming if j.id == job), None)
        if item is None:
            return
        if choice in ("refuse", "stop"):
            self._stop(item, "refused")
            return
        with self.lock:
            group = settings.ACCEPT_GROUP.get(item.kind, "")
            if choice == "always" and not self._may_skip(item):
                choice = "once"
            if choice == "always":
                self.trusted.add((item.sender, group))
            same = [j for j in self.incoming if j.state == "waiting" and not j.decided.is_set()
                    and (j is item or (choice == "always" and j.sender == item.sender
                                       and settings.ACCEPT_GROUP.get(j.kind) == group))]
            for one in same:
                one.allowed = True
                one.decided.set()

    # ---- 给界面 ----

    def state(self) -> dict[str, Any]:
        tasks = load_tasks()
        with self.lock:
            return {
                "room": {
                    "active": self.client is not None,
                    "host": self.server is not None,
                    "me": self.client.me if self.client else "",
                    "port": self.server.port if self.server else 0,
                    "problem": self.problem,
                    "members": self.members,
                },
                "agents": [
                    {
                        "alias": a, "family": s.family, "state": s.state, "busy": s.busy,
                        "done": s.done, "error": s.error, "kinds": s.kinds, "note": s.note,
                        "account": s.account, "workspace": s.workspace is not None,
                        "notes": global_notes(a.split("-")[0]) if s.spec or s.generator else "",
                    }
                    for a, s in self.shared.items()
                ],
                "limit": self.limit, "used": self.used,
                "settings": settings.load(self.home), "config_problem": self.config_problem,
                "share_progress": self.share_progress,
                "incoming": [
                    {
                        "id": j.id, "agent": j.agent, "role": j.role, "title": j.title,
                        "kind": j.kind, "decided": j.decided.is_set(),
                        "sender": j.sender, "from": j.sender_name, "state": j.state,
                        "detail": j.detail, "size": len(j.system) + len(j.user),
                        "seconds": j.seconds or round(time.time() - j.started),
                    }
                    for j in reversed(self.incoming)
                ],
                "tasks": tasks,
            }


def _public(task: dict[str, Any]) -> dict[str, Any]:
    """给成员看的进度：只有标题、步骤和状态，不含路径、模型回答和报错。"""
    end = time.time() if task["status"] == "running" else task["updated"]
    return {
        "kind": task["kind"], "title": task["title"], "status": task["status"],
        "elapsed": round(end - task["started"]),
        "stages": [
            {
                "name": stage["name"],
                "steps": [{k: step[k] for k in ("name", "agent", "state", "seconds")}
                          for step in stage["steps"]],
            }
            for stage in task["stages"]
        ],
    }
