"""按每台机器的实际情况生成配置：实测哪些模型能用，再据此分配角色。

不同的人装的 CLI、登录的账号、安装目录都不一样，所以不能靠"文件在不在"判断，
必须真实调用一次。
"""
from __future__ import annotations

import asyncio
import re
import shutil
from dataclasses import dataclass, replace
from pathlib import Path

import httpx

from .config import _AVAILABLE, _DEFAULT_TRANSPORT, OLLAMA_URL, ModelSpec, _env, local_specs
from .llm import LLMError, complete, extract_json

PROBE_TIMEOUT = 120

# (错误里出现的字样, 给用户的说明)。只做提示，原始错误照样显示。
_HINTS = [
    (r"on hold|restricted|suspended|banned", "账号被限制，请按提示处理账号，或改用别的模型"),
    (r"not eligible|verify your account", "账号需要验证，请先单独运行一次该 CLI 按提示完成"),
    (r"log ?in|logged out|unauthori[sz]ed|\b401\b|authenticat|api key", "没有登录或密钥无效"),
    (r"quota|rate.?limit|usage limit|\b429\b", "额度用完或被限流，稍后再试"),
    (r"超时", "没有在限定时间内回答，可能是网络或代理问题"),
]


@dataclass(frozen=True)
class Probe:
    alias: str
    spec: ModelSpec | None
    ok: bool
    detail: str = ""


def hint_for(message: str) -> str:
    for pattern, hint in _HINTS:
        if re.search(pattern, message, re.IGNORECASE):
            return hint
    return ""


def candidate(alias: str) -> tuple[ModelSpec | None, str]:
    """选这台机器上值得一试的接入方式：先命令行，再 API。"""
    if alias.startswith("local"):
        return local_specs()[alias], ""
    cli = _AVAILABLE.get((alias, "cli"))
    if cli is not None:
        spec = cli()
        if spec.cli_available():
            return spec, ""
    api = _AVAILABLE.get((alias, "api"))
    if api is not None:
        spec = api()
        if spec.api_key:
            return spec, ""
        return None, f"没装命令行，也没设置 {spec.api_key_env}"
    return None, "没装命令行"


async def probe(alias: str) -> Probe:
    spec, reason = candidate(alias)
    if spec is None:
        return Probe(alias, None, False, reason)
    quick = replace(spec, cli_timeout=PROBE_TIMEOUT) if spec.is_cli else spec
    try:
        raw = await complete(quick, "你是测试助手，只输出 JSON。", '输出 {"ok": true}')
        extract_json(raw)
    except (LLMError, ValueError, OSError) as exc:
        message = " ".join(str(exc).split())
        hint = hint_for(message)
        return Probe(alias, spec, False, f"{hint}（{message[:90]}…）" if hint else message[:200])
    return Probe(alias, spec, True)


def find_local_models() -> list[str]:
    """问本机的 Ollama 装了哪些文字模型，大的在前。没在运行就返回空。"""
    base = _env("LOCAL_BASE_URL", OLLAMA_URL).rstrip("/")
    try:
        with httpx.Client(trust_env=False, timeout=3) as client:
            if base.endswith("/v1"):
                return [m["id"] for m in client.get(base + "/models").json()["data"]
                        if "embed" not in m["id"].lower()]
            models = client.get(base + "/api/tags").json()["models"]
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return []
    models = [m for m in models if "embed" not in m["name"].lower()]
    return [m["name"] for m in sorted(models, key=lambda m: -m.get("size", 0))]


async def probe_all() -> list[Probe]:
    aliases = [*_DEFAULT_TRANSPORT, *local_specs()]
    return list(await asyncio.gather(*(probe(alias) for alias in aliases)))


def update_env(path: Path, values: dict[str, str]) -> None:
    """更新 .env 里的指定项，其他内容和注释原样保留；改之前备份成 .env.bak。"""
    lines: list[str] = []
    if path.exists():
        shutil.copyfile(path, path.with_name(path.name + ".bak"))
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    pending = dict(values)
    out: list[str] = []
    for line in lines:
        key = line.split("=", 1)[0].strip()
        if "=" in line and not line.lstrip().startswith("#") and key in values:
            if key in pending:  # 重复的键只保留一处，避免旧值仍然生效
                out.append(f"{key}={pending.pop(key)}")
            continue
        out.append(line)
    if pending:
        if out and out[-1].strip():
            out.append("")
        out.append("# 以下由 `setup` 按本机实测结果生成，可手工修改")
        out += [f"{key}={value}" for key, value in pending.items()]
    path.write_text("\n".join(out) + "\n", encoding="utf-8")
