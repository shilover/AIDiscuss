"""让讨论、写代码、验收和素材任务用上联机成员共享的能力。

discuss / execute / assets 是单独的进程，通过 gui 进程留下的房间信息直接连房间。
"""
from __future__ import annotations

import asyncio
import json
import re
import secrets
import time
from pathlib import Path
from typing import Any

from .config import ModelSpec, runtime_dir
from .generators import SUFFIXES, Generator, Request
from .llm import LLMError
from .room import RoomClient, RoomError, find_secrets

NETWORK_GRACE = 60.0  # 断网多久以内继续等，不放弃已经在跑的请求
MAX_ASSET = 60_000_000

_client: RoomClient | None = None
_title = ""


def session_file() -> Path:
    return runtime_dir() / "room.json"


def set_title(title: str) -> None:
    global _title
    _title = title


def split_alias(alias: str) -> tuple[str, str] | None:
    """「笔记本/codex」 -> (笔记本, codex)；本机模型返回 None。"""
    member, sep, model = alias.rpartition("/")
    return (member, model) if sep and member and model else None


def connect() -> RoomClient:
    client = RoomClient.load(session_file())
    if client is None:
        raise RoomError("还没有进房间，请先在 gui 里加入")
    return client


def list_team(client: RoomClient | None = None, *, include_self: bool = False) -> dict[str, dict]:
    """在线成员共享的全部能力：{"笔记本/codex": {member, alias, family, kinds, ...}}。"""
    client = client or connect()
    try:
        # 不经 sync，避免用空的列表覆盖 gui 上报的内容
        members = client.call("/members", {})["members"]
    except OSError as exc:
        raise RoomError(f"连不上房间：{exc}") from exc
    return {
        f"{m['name']}/{a['alias']}": {**a, "member": m["id"]}
        for m in members
        if m["online"] and (include_self or m["id"] != client.me)
        for a in m["agents"]
    }


def remote_spec(name: str, agent: dict[str, Any]) -> ModelSpec:
    return ModelSpec(
        alias=name, family=agent["family"], transport="remote",
        remote=(agent["member"], agent["alias"]), kinds=tuple(agent["kinds"]),
    )


def add_remote_models(models: dict[str, ModelSpec], aliases: list[str]) -> None:
    """把用到的 成员/模型 加进注册表。用到了却连不上就报错，不悄悄换成别的模型。"""
    global _client
    wanted = [alias for alias in dict.fromkeys(aliases) if split_alias(alias)]
    if not wanted:
        return
    client = connect()
    team = list_team(client, include_self=True)
    for alias in wanted:
        if alias not in team or "ask" not in team[alias]["kinds"]:
            online = "、".join(n for n, a in team.items() if "ask" in a["kinds"]) or "无"
            raise RoomError(f"{alias} 现在不在线或没有共享。目前可用：{online}")
        models[alias] = remote_spec(alias, team[alias])
    _client = client


def _role_of(system: str) -> str:
    match = re.search(r'"role":\s*"(\w+)"', system)
    return match.group(1) if match else ""


async def request(
    client: RoomClient, spec_alias: str, target: tuple[str, str], kind: str,
    system: str, user: str, *, role: str = "", job: str = "", title: str = "",
) -> str:
    """发一个请求并等结果。job 相同的重发不会让对方多跑一次。"""
    leaked = find_secrets(system + user)
    if leaked:
        raise LLMError(
            f"材料里疑似有{'、'.join(leaked)}，没有发给 {spec_alias}。请先从仓库里移走再试"
        )
    job = job or secrets.token_hex(8)
    body = {"id": job, "to": target[0], "agent": target[1], "kind": kind, "role": role,
            "title": title or _title, "system": system, "user": user}
    lost: float | None = None
    asked = False
    try:
        while True:
            try:
                if not asked:  # 编号不变，回执丢了重发也不会让对方多跑一次
                    await asyncio.to_thread(client.call, "/ask", body, 60)
                    asked = True
                reply = await asyncio.to_thread(client.call, "/wait", {"job": job, "wait": 20}, 40)
                lost = None
            except OSError as exc:
                lost = lost or time.monotonic()
                if time.monotonic() - lost > NETWORK_GRACE:
                    raise LLMError(f"和房间断开了：{exc}") from exc
                await asyncio.sleep(2)
                continue
            if reply["state"] == "done":
                return reply["text"]
            if reply["state"] == "error":
                raise LLMError(f"{spec_alias}：{reply['text']}")
    except RoomError as exc:
        raise LLMError(f"{spec_alias}：{exc}") from exc
    except asyncio.CancelledError:
        _forget(client, job)
        raise


def _forget(client: RoomClient, job: str) -> None:
    try:
        client.call("/cancel", {"job": job}, 5)
    except (OSError, RoomError):
        pass


async def ask_remote(
    spec: ModelSpec, system: str, user: str, *,
    client: RoomClient | None = None, kind: str = "ask", job: str = "",
) -> str:
    client = client or _client or connect()
    return await request(client, spec.alias, spec.remote, kind, system, user,
                         role=_role_of(system), job=job)


def remote_generators(client: RoomClient | None = None) -> dict[str, Generator]:
    found = {}
    for name, agent in list_team(client).items():
        for kind in ("image", "audio"):
            if kind in agent["kinds"]:
                found[name] = Generator(
                    name, kind, agent["family"], "remote", agent["note"],
                    remote=(agent["member"], agent["alias"]),
                )
    return found


async def generate_remote(generator: Generator, item: Request, folder: Path) -> Path:
    client = _client or connect()
    job = secrets.token_hex(8)
    text = await request(client, generator.alias, generator.remote, generator.kind,
                         "", item.dump(), role="素材", job=job)
    try:
        name = str(json.loads(text)["file"])
        suffix = Path(name).suffix.lower()
        if suffix not in SUFFIXES[generator.kind]:
            raise LLMError(f"{generator.alias} 传回了不认识的文件类型")
        data = await asyncio.to_thread(client.download, job, name, MAX_ASSET)
    except (ValueError, KeyError, TypeError) as exc:
        raise LLMError(f"{generator.alias} 的回复格式不对") from exc
    except (RoomError, OSError) as exc:
        raise LLMError(f"{generator.alias} 的文件没取回来：{exc}") from exc
    # 文件名自己定，不用对方给的
    target = folder / f"raw-{secrets.token_hex(4)}{suffix}"
    target.write_bytes(data)
    await asyncio.to_thread(_forget, client, job)  # 让房主释放暂存
    return target
