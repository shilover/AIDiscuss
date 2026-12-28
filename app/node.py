"""本机节点：开房或加入房间，共享自己的模型，替成员跑请求。界面只是它的外壳。"""
from __future__ import annotations

import asyncio
import os
import secrets
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import ModelSpec, build_models, runtime_dir
from .llm import LLMError, complete, kill_tree
from .progress import load_tasks
from .remote import session_file
from .room import DEFAULT_PORT, Invite, RoomClient, RoomError, RoomServer, clean_name, local_addresses

SYNC_EVERY = 3.0
CONFIRM_EVERY = 4.0
DEFAULT_LIMIT = 20
MAX_REPLY = 400_000

Runner = Callable[..., Any]


@dataclass
class Shared:
    """一个可以共享的本机模型。"""

    spec: ModelSpec
    state: str = "off"  # off | testing | on
    busy: bool = False
    done: int = 0
    error: str = ""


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
    state: str = "waiting"  # waiting | running | done | failed | refused | cancelled
    detail: str = ""
    started: float = field(default_factory=time.time)
    seconds: int = 0
    decided: threading.Event = field(default_factory=threading.Event)
    allowed: bool = False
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
    def __init__(self, models: dict[str, ModelSpec] | None = None, run: Runner = complete) -> None:
        self.lock = threading.RLock()
        self.run = run
        self.server: RoomServer | None = None
        self.client: RoomClient | None = None
        self.members: list[dict[str, Any]] = []
        self.problem = ""
        self.extra_hosts: list[str] = []
        self.trusted: set[str] = set()   # 这次房间里不用逐次确认的成员
        self.auto_accept = False         # 无人值守：房间里所有人的请求都直接跑
        self.limit = DEFAULT_LIMIT       # 这次房间里最多替别人跑几次
        self.used = 0
        self.share_progress = True
        self.incoming: list[Incoming] = []
        self.generation = 0              # 离开房间后，旧线程据此退出
        available = build_models() if models is None else models
        self.shared = {
            alias: Shared(spec)
            for alias, spec in available.items()
            if spec.can_isolate and (spec.cli_available() if spec.is_cli else spec.api_key)
        }

    # ---- 房间 ----

    def _client_id(self) -> str:
        """这台电脑的随机身份，断线重连时认得出是同一个人。"""
        path = runtime_dir() / "client_id"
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
            server = RoomServer(port)
            member = server.room.join(server.room.key, name, self._client_id(), host=True)
            self.server = server
            self.extra_hosts = [h.strip().strip("[]") for h in extra.replace("，", ",").split(",")
                                if h.strip()]
            self._enter(RoomClient("127.0.0.1", server.port, server.fingerprint,
                                   member.token, member.id, member.name))

    def join(self, code: str, name: str, address: str = "") -> None:
        invite = Invite.decode(code)
        if self.client:
            raise RoomError("已经在房间里了")
        client = RoomClient.join(invite, clean_name(name), self._client_id(), address)
        with self.lock:
            if self.client:
                raise RoomError("已经在房间里了")
            self._enter(client)

    def _enter(self, client: RoomClient) -> None:
        self.client, self.problem = client, ""
        self.trusted, self.used, self.members = set(), 0, []
        self.generation += 1
        client.save(session_file())
        for target in (self._sync_loop, self._poll_loop):
            threading.Thread(target=target, args=(client, self.generation), daemon=True).start()

    def leave(self, problem: str = "") -> None:
        with self.lock:
            client, server = self.client, self.server
            self.client = self.server = None
            self.auto_accept = False  # 下一个房间可能是另一批人，要重新打开
            self.members, self.problem = [], problem
            self.generation += 1
            for job in self.incoming:
                self._stop(job, "cancelled")
            try:
                session_file().unlink(missing_ok=True)
            except OSError:
                pass  # 正被别的程序读着；离开后里面的身份已经没用了
        if client and not problem:
            try:
                client.call("/leave", {}, 3)
            except (OSError, RoomError):
                pass
        if server:
            server.close()

    def kick(self, member: str) -> None:
        if self.client:
            self.client.call("/kick", {"member": member})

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
                return
            if item.state != "off":
                return
            item.state, item.error = "testing", ""
        threading.Thread(target=self._test, args=(item,), daemon=True).start()

    def _test(self, item: Shared) -> None:
        error = ""
        try:
            asyncio.run(check_isolated(item.spec, self.run))
        except (LLMError, OSError, ValueError) as exc:
            error = " ".join(str(exc).split())[:200] or "测试失败"
        with self.lock:
            if item.state == "testing":  # 测试期间可能被关掉
                item.state, item.error = ("off", error) if error else ("on", "")

    def _free(self) -> list[str]:
        with self.lock:
            if self.used >= self.limit:
                return []
            return [a for a, s in self.shared.items() if s.state == "on" and not s.busy]

    # ---- 后台循环 ----

    def _sync_loop(self, client: RoomClient, generation: int) -> None:
        while generation == self.generation:
            with self.lock:
                open_ = self.used < self.limit
                agents = [
                    {"alias": a, "family": s.spec.family, "busy": s.busy, "done": s.done}
                    for a, s in self.shared.items()
                    if s.state == "on" and (open_ or s.busy)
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
        )
        with self.lock:
            shared = self.shared.get(item.agent)
            # 以本机状态为准，不相信房间转来的内容
            if shared is None or shared.state != "on" or shared.busy or self.used >= self.limit:
                return
            shared.busy = True
            self.used += 1
            if self.auto_accept or item.sender in self.trusted:
                item.allowed = True
                item.decided.set()
            self.incoming = [*self.incoming[-49:], item]
        threading.Thread(target=self._serve, args=(client, item, shared), daemon=True).start()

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
                text = asyncio.run(self.run(
                    shared.spec, item.system, item.user, isolated=True,
                    on_start=lambda proc: self._started(item, proc)))
            except (LLMError, OSError, ValueError) as exc:
                if item.state == "running":
                    item.state = "failed"
                    item.detail = " ".join(str(exc).split())[:300]
                # 原始报错可能带本机路径，不发给对方
                self._report(client, item, "error", "对方的模型调用失败")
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
                if not ran:
                    self.used -= 1  # 没真正跑，不占次数
            item.seconds = round(time.time() - item.started)
            item.system = ""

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
        if proc:
            kill_tree(proc)

    def set_auto_accept(self, on: bool) -> None:
        with self.lock:
            if on and not self.client:
                raise RoomError("先进房间，再打开自动同意")
            self.auto_accept = on
            for job in self.incoming if on else []:
                if job.state == "waiting" and not job.decided.is_set():
                    job.allowed = True
                    job.decided.set()

    def decide(self, job: str, choice: str) -> None:
        """choice: once | always | refuse | stop"""
        item = next((j for j in self.incoming if j.id == job), None)
        if item is None:
            return
        if choice in ("refuse", "stop"):
            self._stop(item, "refused")
            return
        with self.lock:
            if choice == "always":
                self.trusted.add(item.sender)
            same = [j for j in self.incoming if j.state == "waiting" and not j.decided.is_set()
                    and (j is item or (choice == "always" and j.sender == item.sender))]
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
                        "alias": a, "family": s.spec.family, "state": s.state, "busy": s.busy,
                        "done": s.done, "error": s.error, "notes": global_notes(a),
                    }
                    for a, s in self.shared.items()
                ],
                "limit": self.limit, "used": self.used,
                "auto_accept": self.auto_accept,
                "trusted": sorted(self.trusted), "share_progress": self.share_progress,
                "incoming": [
                    {
                        "id": j.id, "agent": j.agent, "role": j.role, "title": j.title,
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
