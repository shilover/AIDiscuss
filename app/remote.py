"""让讨论和验收用上联机成员共享的模型。

discuss / execute 是单独的进程，通过 gui 进程留下的房间信息直接连房间。
"""
from __future__ import annotations

import asyncio
import re
import secrets
import time
from pathlib import Path

from .config import ModelSpec, runtime_dir
from .llm import LLMError
from .room import RoomClient, RoomError, find_secrets

NETWORK_GRACE = 60.0  # 断网多久以内继续等，不放弃已经在跑的请求

_client: RoomClient | None = None
_title = ""


def session_file() -> Path:
    return runtime_dir() / "room.json"


def set_title(title: str) -> None:
    global _title
    _title = title


def split_alias(alias: str) -> tuple[str, str] | None:
    """「李四/codex」 -> (李四, codex)；本机模型返回 None。"""
    member, sep, model = alias.rpartition("/")
    return (member, model) if sep and member and model else None


def add_remote_models(models: dict[str, ModelSpec], aliases: list[str]) -> None:
    """把用到的 成员/模型 加进注册表。用到了却连不上就报错，不悄悄换成别的模型。"""
    global _client
    wanted = [alias for alias in dict.fromkeys(aliases) if split_alias(alias)]
    if not wanted:
        return
    client = RoomClient.load(session_file())
    if client is None:
        raise RoomError(f"{', '.join(wanted)} 是联机成员的模型，请先用 gui 加入房间")
    try:
        # 不经 sync，避免用空的 agent 列表覆盖 gui 上报的内容
        members = client.call("/members", {})["members"]
    except OSError as exc:
        raise RoomError(f"连不上房间：{exc}") from exc
    shared = {
        f"{m['name']}/{a['alias']}": (m["id"], a)
        for m in members
        if m["online"]
        for a in m["agents"]
    }
    for alias in wanted:
        if alias not in shared:
            online = "、".join(shared) or "无"
            raise RoomError(f"{alias} 现在不在线或没有共享。目前可用：{online}")
        member_id, agent = shared[alias]
        models[alias] = ModelSpec(
            alias=alias, family=agent["family"], transport="remote",
            remote=(member_id, agent["alias"]),
        )
    _client = client


def _role_of(system: str) -> str:
    match = re.search(r'"role":\s*"(\w+)"', system)
    return match.group(1) if match else ""


async def ask_remote(
    spec: ModelSpec, system: str, user: str, *, client: RoomClient | None = None
) -> str:
    client = client or _client
    if client is None:
        raise LLMError("还没有加入房间")
    leaked = find_secrets(system + user)
    if leaked:
        raise LLMError(
            f"材料里疑似有{'、'.join(leaked)}，没有发给 {spec.alias}。请先从仓库里移走再试"
        )
    member, agent = spec.remote
    job = secrets.token_hex(8)
    body = {"id": job, "to": member, "agent": agent, "role": _role_of(system),
            "title": _title, "system": system, "user": user}
    try:
        lost: float | None = None
        asked = False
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
                raise LLMError(f"{spec.alias}：{reply['text']}")
    except RoomError as exc:
        raise LLMError(f"{spec.alias}：{exc}") from exc
    except OSError as exc:
        raise LLMError(f"连不上房间：{exc}") from exc
    except asyncio.CancelledError:
        try:
            client.call("/cancel", {"job": job}, 5)
        except (OSError, RoomError):
            pass
        raise
