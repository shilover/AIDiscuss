"""统一模型调用层：支持本地 CLI（claude / codex / dsh / agy）与云端 API。"""
from __future__ import annotations

import asyncio
import functools
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

import httpx
from pydantic import BaseModel

from .config import ModelSpec

T = TypeVar("T", bound=BaseModel)

TRUNCATED_NOTE = "\n\n... (内容超长已截断，请基于已有信息作答)"


class LLMError(RuntimeError):
    pass


class PlainError(LLMError):
    """原因里没有本机路径和程序输出，可以原样告诉联机的对方。"""


# ---------------------------------------------------------------- JSON 解析


def extract_json(text: str) -> dict[str, Any]:
    """从模型输出里抠出 JSON 对象，容忍 ```json 包裹和前后废话。"""
    cleaned = re.sub(r"^```(?:json)?", "", text.strip(), flags=re.IGNORECASE).strip()
    cleaned = re.sub(r"```$", "", cleaned.strip()).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end == -1 or end < start:
        raise LLMError(f"响应中没有 JSON 对象: {text[:200]!r}")
    return json.loads(cleaned[start : end + 1])


# ---------------------------------------------------------------- CLI 传输


def _render_prompt(spec: ModelSpec, text: str) -> list[str]:
    """按 CLI 的约定把 prompt 拼进 argv（有的要 -p，有的直接位置传）。"""
    return [spec.cli_prompt_flag, text] if spec.cli_prompt_flag else [text]


DSH_ISOLATED_TASK = (
    "Do the task described in AGENTS.md, which is already included in your instructions. "
    "Output only what it asks for, with no extra commentary."
)


@functools.lru_cache(maxsize=4)
def dsh_no_tools_patch(command: tuple[str, ...]) -> str:
    """生成关掉 dsh 全部工具的补丁。插件名随版本变化，所以现查现写。"""
    _, out, _ = run_process([*command, "--dump-config"], timeout=60)
    entries = re.findall(
        r"^- id: (\S+)\r?\n  name: (.+?)\r?$", out.decode("utf-8", "replace"), re.MULTILINE
    )
    if not any(name == "tool-fs" for name, _ in entries):
        raise LLMError("这个版本的 dsh 结构不认识，无法关掉工具")
    off = r"(tool-(?!result)|web|skill|subagent|workflow|code-runtime|plan-mode)"
    lines = [
        f"- id: {name}\n  name: {package}\n  disabled: true\n"
        for name, package in entries
        if re.match(off, name)
    ]
    # 没有读文件的工具，材料改由 AGENTS.md 带进去，默认上限只有 64 KB
    package = dict(entries).get("agent-instructions", "'@deepseek-ai/dsh-agent-instructions'")
    lines.append(
        f"- id: agent-instructions\n  name: {package}\n  config:\n    maxBytes: 8000000\n"
    )
    return "".join(lines)


def _build_cli_invocation(
    spec: ModelSpec,
    system: str,
    user: str,
    temp_dir: str,
    *,
    write: bool = False,
    isolated: bool = False,
) -> tuple[list[str], str | None, Path | None]:
    """构造 CLI 调用。返回 (argv, stdin_text, 结果文件)。"""
    if isolated:
        argv = list(spec.cli_isolated_command)
    else:
        argv = list(spec.cli_write_command if write else spec.cli_command)
    if spec.cli_model_flag and spec.cli_model:
        argv += [spec.cli_model_flag, spec.cli_model]
    result_file: Path | None = None
    if spec.cli_output_mode == "file":
        result_file = Path(temp_dir) / "result.txt"
        argv += [spec.cli_output_flag, str(result_file)]
    body = user

    if spec.cli_system_flag:
        argv += [spec.cli_system_flag, system]
    elif system:
        # 没有 system 参数通道的 CLI，把 system 拼进正文
        body = f"{system}\n\n{user}"

    if "{no_tools}" in argv:
        patch = Path(temp_dir) / "no-tools.yml"
        base = tuple(argv[: argv.index("--patch")])
        patch.write_text(dsh_no_tools_patch(base), encoding="utf-8")
        argv[argv.index("{no_tools}")] = str(patch)
        (Path(temp_dir) / "AGENTS.md").write_text(body, encoding="utf-8")
        return [*argv, DSH_ISOLATED_TASK], None, result_file

    if spec.cli_prompt_mode == "file":
        # 走临时文件：不受命令行长度限制
        prompt_file = Path(temp_dir) / "prompt.md"
        prompt_file.write_text(body, encoding="utf-8")
        argv += _render_prompt(spec, spec.cli_file_task.format(path=prompt_file))
        return argv, None, result_file

    overhead = sum(len(part) for part in argv)
    if spec.cli_max_prompt_chars:
        budget = spec.cli_max_prompt_chars - overhead
        if budget > 0 and len(body) > budget:
            body = body[: max(0, budget - len(TRUNCATED_NOTE))] + TRUNCATED_NOTE

    if spec.cli_prompt_mode == "arg":
        argv += _render_prompt(spec, body)
        return argv, None, result_file
    if spec.cli_stdin_arg:
        argv.append(spec.cli_stdin_arg)
    return argv, body, result_file


def _resolve_program(name: str) -> str:
    """Windows 下 subprocess 不认 PATHEXT，需要显式解析 dsh.cmd 这类包装。"""
    found = shutil.which(name)
    return found or name


_ACTIVE: set[subprocess.Popen] = set()


def kill_tree(proc: subprocess.Popen) -> None:
    """结束进程和它启动的所有子进程。

    只结束直接子进程不够：CLI 往往再拉起 node 等进程，它们可能继续改文件。
    """
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
            capture_output=True,
            check=False,
        )
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    try:
        proc.kill()
    except OSError:
        pass


def run_process(
    argv: list[str] | str,
    *,
    cwd: str | Path | None = None,
    env: dict[str, str] | None = None,
    stdin_text: str | None = None,
    timeout: float | None = None,
    shell: bool = False,
    on_start: Callable[[subprocess.Popen], None] | None = None,
) -> tuple[int, bytes, bytes]:
    """运行命令并返回 (退出码, stdout, stderr)；超时结束整个进程树后抛 TimeoutExpired。"""
    proc = subprocess.Popen(
        argv,
        cwd=str(cwd) if cwd else None,
        env=env,
        shell=shell,
        stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=os.name != "nt",
    )
    data = stdin_text.encode("utf-8") if stdin_text is not None else None
    _ACTIVE.add(proc)
    if on_start:
        on_start(proc)
    try:
        out, err = proc.communicate(data, timeout=timeout)
    except BaseException:  # 超时、Ctrl+C 都不能留下还在改文件的子进程
        kill_tree(proc)
        try:
            proc.communicate(timeout=10)
        except (subprocess.TimeoutExpired, ValueError, OSError):
            pass
        raise
    finally:
        _ACTIVE.discard(proc)
    return proc.returncode, out, err


def _run_cli(
    spec: ModelSpec,
    system: str,
    user: str,
    *,
    cwd: Path | None = None,
    write: bool = False,
    isolated: bool = False,
    on_start: Callable[[subprocess.Popen], None] | None = None,
) -> str:
    """调用一次 CLI。

    不给 cwd 时在空的临时目录里运行：讨论只看材料包，也避免 CLI 顺着
    目录加载无关的 AGENTS.md / CLAUDE.md。
    """
    if write and not (spec.can_write and cwd):
        raise LLMError(f"模型 {spec.alias} 不能用来写代码")
    if isolated and (write or cwd or not spec.can_isolate):
        raise LLMError(f"模型 {spec.alias} 不支持隔离调用")
    temp_dir = tempfile.mkdtemp(prefix="aidiscuss_")
    try:
        argv, stdin_text, result_file = _build_cli_invocation(
            spec, system, user, temp_dir, write=write, isolated=isolated
        )
        argv[0] = _resolve_program(argv[0])
        env = dict(os.environ)
        env.update(dict(spec.cli_write_env if write else spec.cli_env))
        try:
            code, raw_out, raw_err = run_process(
                argv,
                cwd=cwd or temp_dir,
                env=env,
                stdin_text=stdin_text,
                timeout=spec.cli_timeout,
                on_start=on_start,
            )
        except (FileNotFoundError, PermissionError) as exc:
            raise LLMError(f"找不到或无法运行 CLI 命令 {argv[0]!r}: {exc}") from exc
        except subprocess.TimeoutExpired as exc:
            raise LLMError(f"CLI 超时（{spec.cli_timeout}s）: {spec.alias}") from exc
        out = raw_out.decode("utf-8", errors="replace")
        err = raw_err.decode("utf-8", errors="replace")
        if code != 0:
            raise LLMError(f"CLI 退出码 {code}: {_cli_error_detail(spec, out, err)}")
        if result_file is not None:
            if not result_file.is_file():
                raise LLMError(f"CLI 没有写出结果文件: {err.strip()[-400:]}")
            return result_file.read_text(encoding="utf-8", errors="replace")
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)

    if spec.cli_output_mode == "json_result":
        try:
            payload = json.loads(out)
        except json.JSONDecodeError as exc:
            raise LLMError(f"CLI 输出不是 JSON: {out[:300]!r}") from exc
        if payload.get("is_error"):
            raise LLMError(
                f"CLI 返回错误: {str(payload.get(spec.cli_result_field))[:300]}"
            )
        return str(payload.get(spec.cli_result_field, ""))
    return out


def _cli_error_detail(spec: ModelSpec, out: str, err: str) -> str:
    """失败时优先取 JSON 里的错误说明，账号问题通常写在那里。"""
    if spec.cli_output_mode == "json_result":
        try:
            payload = json.loads(out)
            detail = payload.get("error") or payload.get(spec.cli_result_field)
            if detail:
                return str(detail)[:400]
        except (json.JSONDecodeError, AttributeError):
            pass
    return (err.strip() or out.strip())[-400:]


# ---------------------------------------------------------------- API 传输


async def _post(
    client: httpx.AsyncClient,
    url: str,
    *,
    headers: dict[str, str],
    body: dict[str, Any],
    timeout: float = 240.0,
) -> dict[str, Any]:
    last: Exception | None = None
    for attempt in range(3):
        try:
            resp = await client.post(url, headers=headers, json=body, timeout=timeout)
            if resp.status_code >= 400:
                raise LLMError(f"HTTP {resp.status_code}: {resp.text[:400]}")
            return resp.json()
        except (httpx.HTTPError, LLMError, json.JSONDecodeError) as exc:
            last = exc
            if attempt < 2:
                await asyncio.sleep(2**attempt)
    raise LLMError(f"请求失败: {last}")


async def _call_anthropic(
    client: httpx.AsyncClient, spec: ModelSpec, system: str, user: str, max_tokens: int
) -> str:
    body = {
        "model": spec.model,
        "max_tokens": max_tokens,
        "temperature": spec.temperature,
        "system": system,
        "messages": [
            {"role": "user", "content": user},
            {"role": "assistant", "content": "{"},
        ],
    }
    headers = {
        "x-api-key": spec.api_key,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }
    data = await _post(client, spec.base_url, headers=headers, body=body)
    text = "".join(
        part.get("text", "")
        for part in data.get("content", [])
        if part.get("type") == "text"
    )
    return "{" + text


async def _call_openai_compat(
    client: httpx.AsyncClient, spec: ModelSpec, system: str, user: str, max_tokens: int
) -> str:
    body = {
        "model": spec.model,
        "temperature": spec.temperature,
        "max_tokens": max_tokens,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
    }
    headers = {
        "Authorization": f"Bearer {spec.api_key}",
        "Content-Type": "application/json",
    }
    data = await _post(client, spec.base_url, headers=headers, body=body)
    choices = data.get("choices") or []
    if not choices:
        raise LLMError(f"响应缺少 choices: {json.dumps(data)[:300]}")
    return choices[0]["message"]["content"]


async def _call_gemini(
    client: httpx.AsyncClient, spec: ModelSpec, system: str, user: str, max_tokens: int
) -> str:
    url = f"{spec.base_url}/{spec.model}:generateContent?key={spec.api_key}"
    body = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": user}]}],
        "generationConfig": {
            "temperature": spec.temperature,
            "maxOutputTokens": max_tokens,
            "responseMimeType": "application/json",
        },
    }
    data = await _post(
        client, url, headers={"Content-Type": "application/json"}, body=body
    )
    candidates = data.get("candidates") or []
    if not candidates:
        raise LLMError(f"响应缺少 candidates: {json.dumps(data)[:300]}")
    parts = candidates[0].get("content", {}).get("parts", [])
    return "".join(part.get("text", "") for part in parts)


async def _call_ollama(
    client: httpx.AsyncClient, spec: ModelSpec, system: str, user: str, max_tokens: int
) -> str:
    # 用原生接口：兼容接口不能指定上下文长度，超出时会不声不响地丢掉开头
    body = {
        "model": spec.model,
        "stream": False,
        "format": "json",
        "options": {
            "temperature": spec.temperature,
            "num_ctx": spec.context_tokens,
            "num_predict": max_tokens,
        },
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
    }
    data = await _post(client, spec.base_url, headers={}, body=body, timeout=1100.0)
    return (data.get("message") or {}).get("content") or ""


def _check_context(spec: ModelSpec, text: str, max_tokens: int) -> None:
    """粗略估算：中文约 1 字 1 token，其他约 4 字符 1 token。宁可报错，也不让材料被截断。"""
    wide = sum(ord(ch) > 0x2E80 for ch in text)
    needed = wide + (len(text) - wide) // 3 + max_tokens
    if needed > spec.context_tokens:
        raise LLMError(
            f"材料约 {needed:,} token，超过 {spec.model} 的上下文 {spec.context_tokens:,}。"
            "请调大 LOCAL_CONTEXT（更占显存），或调小 --context-budget"
        )


_API_DISPATCH = {
    "ollama": _call_ollama,
    "anthropic": _call_anthropic,
    "openai_compat": _call_openai_compat,
    "gemini": _call_gemini,
}


# ---------------------------------------------------------------- 对外入口


async def run_blocking(func: Any, *args: Any, **kwargs: Any) -> Any:
    """在线程里运行会等待子进程的函数，Ctrl+C 时一并结束子进程。

    取消协程不会停掉工作线程，不结束子进程的话程序会一直卡在那里。
    """
    try:
        return await asyncio.to_thread(func, *args, **kwargs)
    except asyncio.CancelledError:
        for proc in list(_ACTIVE):
            kill_tree(proc)
        raise


async def complete(
    spec: ModelSpec,
    system: str,
    user: str,
    *,
    max_tokens: int | None = None,
    cwd: Path | None = None,
    write: bool = False,
    isolated: bool = False,
    on_start: Callable[[subprocess.Popen], None] | None = None,
) -> str:
    """cwd / write 只对 CLI 有效：api 传输没有读写文件的能力。"""
    if spec.is_remote:
        if write:
            raise LLMError("其他电脑的模型不能直接写这台的仓库")
        from .remote import ask_remote  # 延迟导入：不联机时用不到

        return await ask_remote(spec, system, user)
    if spec.is_cli:
        return await run_blocking(
            _run_cli, spec, system, user,
            cwd=cwd, write=write, isolated=isolated, on_start=on_start,
        )
    if write:
        raise LLMError(f"模型 {spec.alias} 走的是 api，不能用来写代码")

    if not spec.ready:
        raise LLMError(
            f"缺少 API Key: 请设置环境变量 {spec.api_key_env}（模型 {spec.alias}）"
        )
    handler = _API_DISPATCH.get(spec.provider)
    if handler is None:
        raise LLMError(f"未知 provider: {spec.provider}")
    limit = max_tokens or spec.max_tokens
    local = bool(spec.context_tokens)
    if local:
        _check_context(spec, system + user, limit)
    # 本地地址不走系统代理
    async with httpx.AsyncClient(trust_env=not local) as client:
        return await handler(client, spec, system, user, limit)


async def complete_json(
    spec: ModelSpec,
    system: str,
    user: str,
    schema: type[T],
    *,
    attempts: int = 2,
    cwd: Path | None = None,
) -> T:
    """调用模型并把结果解析成 schema；解析失败会自动重试。"""
    last: Exception | None = None
    for i in range(attempts):
        prompt = user
        if i > 0:
            prompt += (
                "\n\n【重要】上一次输出不是合法 JSON，"
                "请严格只输出一个 JSON 对象，不要任何解释文字、不要 Markdown 代码块。"
            )
        try:
            raw = await complete(spec, system, prompt, cwd=cwd)
            return schema.model_validate(extract_json(raw))
        except (LLMError, ValueError) as exc:
            last = exc
    raise LLMError(f"无法把模型输出解析为 {schema.__name__}: {last}")
