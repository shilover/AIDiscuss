"""配置：.env 加载 + 模型注册表（支持 api / cli 两种传输方式）。"""
from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path


def load_dotenv(path: Path) -> None:
    """极简 .env 加载器：不覆盖已存在的环境变量。"""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _env(key: str, default: str = "") -> str:
    return os.environ.get(key, default) or default


def runtime_dir() -> Path:
    """本机运行时状态（最近任务、房间身份等），不进版本库。"""
    default = Path(__file__).resolve().parent.parent / ".runtime"
    return Path(_env("AIDISCUSS_RUNTIME", str(default)))


@dataclass(frozen=True)
class ModelSpec:
    """一个可调用的模型端点（本地 CLI 或云端 API）。"""

    alias: str
    family: str = ""                 # 模型厂家：写代码与验收要求不同厂家
    transport: str = "api"           # api | cli
    provider: str = ""               # anthropic | openai_compat | gemini
    model: str = ""
    base_url: str = ""
    api_key_env: str = ""
    temperature: float = 0.3
    max_tokens: int = 4096

    # ---- cli transport ----
    cli_command: tuple[str, ...] = ()
    cli_prompt_mode: str = "stdin"   # stdin | arg | file
    cli_prompt_flag: str = ""        # 例如 -p；空则位置传参
    cli_system_flag: str = ""        # 例如 --append-system-prompt
    cli_output_mode: str = "text"    # text | json_result | file
    cli_output_flag: str = ""        # file 模式下指定结果文件的参数，例如 -o
    cli_result_field: str = "result"  # json_result 模式下取哪个字段
    cli_model_flag: str = ""          # 例如 --model
    cli_model: str = ""               # 传给 cli_model_flag 的值
    cli_max_prompt_chars: int = 0    # 0 表示不限，仅 arg 模式有效
    cli_file_task: str = (
        "Read the file {path} and follow its instructions exactly. "
        "Output only what it asks for, with no extra commentary."
    )
    cli_timeout: int = 900
    cli_extra: tuple[str, ...] = field(default_factory=tuple)
    cli_stdin_arg: str = ""          # stdin 模式下放在末尾的占位参数，例如 codex 的 -
    cli_env: tuple[tuple[str, str], ...] = ()        # 只读调用附加的环境变量
    # 隔离调用：没有任何工具，读不到本机文件。替联机的朋友执行时只用这个。
    cli_isolated_command: tuple[str, ...] = ()
    # 联机成员共享的模型：(成员编号, 对方那边的别名)
    remote: tuple[str, str] = ()
    kinds: tuple[str, ...] = ()      # 联机成员的这个 agent 接受哪些请求
    context_tokens: int = 0          # 本地模型的上下文长度；0 表示不限制
    # 可写调用（execute 的实现者）。cli_write_command 为空表示不支持写代码。
    cli_write_command: tuple[str, ...] = ()
    cli_write_env: tuple[tuple[str, str], ...] = ()

    @property
    def api_key(self) -> str:
        return os.environ.get(self.api_key_env, "") if self.api_key_env else ""

    @property
    def ready(self) -> bool:
        """配置齐了没有。能不能真的用要靠 setup 实测。"""
        if self.is_cli:
            return self.cli_available()
        return self.is_remote or not self.api_key_env or bool(self.api_key)

    @property
    def is_cli(self) -> bool:
        return self.transport == "cli"

    @property
    def is_remote(self) -> bool:
        return self.transport == "remote"

    @property
    def can_isolate(self) -> bool:
        """能否在完全读不到本机文件的情况下回答。API 本来就没有工具。"""
        return bool(self.cli_isolated_command) if self.is_cli else not self.is_remote

    @property
    def can_write(self) -> bool:
        """能否在指定目录里改文件（execute 的 coder 需要）。"""
        return self.is_cli and bool(self.cli_write_command)

    def cli_available(self) -> bool:
        """检查 CLI 可执行文件是否在 PATH 上。"""
        if not self.is_cli or not self.cli_command:
            return False
        return shutil.which(self.cli_command[0]) is not None

    def describe(self) -> str:
        if self.is_remote:
            return "联机成员共享"
        if self.is_cli:
            # 经 node 启动的显示脚本路径，否则看不出是哪个工具
            named = [p for p in self.cli_command[:2] if Path(p).stem.lower() != "node"]
            return named[0] if named else ""
        return f"{self.provider}:{self.model}"


def _codex_candidates() -> list[Path]:
    """Codex 桌面版自带的命令行。目录名是一串会随更新变化的字符，取最新的。"""
    base = os.environ.get("LOCALAPPDATA")
    if not base:
        return []
    found: list[tuple[float, Path]] = []
    for exe in Path(base).glob("OpenAI/Codex/bin/*/codex.exe"):
        try:
            found.append((exe.stat().st_mtime, exe))
        except OSError:
            continue
    return [exe for _, exe in sorted(found, reverse=True)]


def resolve_cli(name: str) -> str:
    """找可执行文件：<名字>_PATH 环境变量 -> PATH -> 几个已知安装位置。"""
    override = _env(f"{name.upper()}_PATH").strip()
    if override:
        return str(Path(override).expanduser())
    found = shutil.which(name)
    if found:
        return found
    home = Path.home()
    candidates = [
        home / ".gemini" / "bin" / f"{name}.exe",
        home / ".gemini" / "bin" / name,
        home / ".local" / "bin" / f"{name}.exe",
        home / ".local" / "bin" / name,
        # 从桌面程序里启动时，PATH 往往不含下面这些
        Path("/opt/homebrew/bin") / name,
        Path("/usr/local/bin") / name,
        home / ".npm-global" / "bin" / name,
    ]
    if name == "ollama":
        candidates.append(
            Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Ollama" / "ollama.exe"
        )
    if name == "codex":
        candidates += _codex_candidates()
        candidates.append(Path("/Applications/Codex.app/Contents/Resources/codex"))
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return name


def _claude_cli() -> ModelSpec:
    exe = resolve_cli("claude")
    return ModelSpec(
        alias="claude",
        family="anthropic",
        transport="cli",
        # 显式禁掉写工具：目标机器上的 Claude 设置可能默认放行编辑
        cli_command=(
            exe, "-p",
            "--disallowedTools", "Edit,Write,NotebookEdit,Bash,PowerShell",
            "--output-format", "json",
        ),
        cli_isolated_command=(
            exe, "-p", "--tools", "", "--restricted", "--strict-mcp-config",
            "--no-session-persistence", "--output-format", "json",
        ),
        cli_write_command=(
            exe, "-p", "--permission-mode", "acceptEdits", "--output-format", "json",
        ),
        cli_prompt_mode="stdin",
        cli_system_flag="--append-system-prompt",
        cli_output_mode="json_result",
        cli_timeout=900,
    )


def _codex_cli() -> ModelSpec:
    exe = resolve_cli("codex")
    common = (exe, "exec", "--ephemeral", "--skip-git-repo-check")
    return ModelSpec(
        alias="codex",
        family="openai",
        transport="cli",
        cli_command=common + ("-s", "read-only"),
        # 只读沙箱仍能读整台电脑，所以要把会读文件、上网、操作电脑的功能都关掉；
        # 用户配置里可能有 MCP，一并不加载
        cli_isolated_command=common
        + ("-s", "read-only", "--ignore-user-config", "--ignore-rules")
        + tuple(
            part
            for feature in (
                "shell_tool", "unified_exec", "apps", "browser_use", "browser_use_external",
                "in_app_browser", "in_app_local_automation", "computer_use", "plugins",
                "remote_plugin", "view_image", "image_generation", "multi_agent", "hooks",
                "goals", "external_agent_memory_import",
            )
            for part in ("--disable", feature)
        )
        + ("-c", 'web_search="disabled"', "-c", "project_doc_max_bytes=0",
           "-c", "include_environment_context=false"),
        cli_write_command=common + ("-s", "workspace-write"),
        cli_prompt_mode="stdin",
        cli_stdin_arg="-",
        cli_output_mode="file",
        cli_output_flag="-o",
        cli_model_flag="-m",
        cli_model=_env("CODEX_MODEL"),
        cli_timeout=900,
    )


def npm_node_entry(cmd_name: str, package: str, rel: str) -> list[str] | None:
    """npm 全局安装的 .cmd 包装在 Windows 上不可靠，改走 node 入口脚本。"""
    exe = shutil.which(resolve_cli(cmd_name))
    if not exe:
        return None
    script = Path(exe).parent / "node_modules" / package / rel
    if not script.is_file():
        return None
    node = shutil.which("node") or "node"
    return [node, str(script)]


def _deepseek_cli() -> ModelSpec:
    # dsh 不读 stdin，且命令行长度受限；改为把 prompt 写文件让它自己读
    base = npm_node_entry("dsh", "@deepseek-ai/dsh", "lib/bin.js") or [resolve_cli("dsh")]
    command = tuple(base) + ("--profile", "headless")
    return ModelSpec(
        alias="deepseek",
        family="deepseek",
        transport="cli",
        cli_command=command,
        # {no_tools} 会换成关掉全部工具的补丁文件，见 llm.dsh_no_tools_patch
        cli_isolated_command=command + ("--patch", "{no_tools}"),
        cli_write_command=command,
        # dsh 默认可写启动目录，两种调用都显式指定，不受用户环境变量影响
        cli_env=(("DSH_PERMISSION_MODE", "read-only"),),
        cli_write_env=(("DSH_PERMISSION_MODE", "workspace-write"),),
        cli_prompt_mode="file",
        cli_system_flag="",
        cli_output_mode="text",
        cli_timeout=900,
    )


def _claude_api() -> ModelSpec:
    return ModelSpec(
        alias="claude",
        family="anthropic",
        transport="api",
        provider="anthropic",
        model=_env("CLAUDE_MODEL", "claude-sonnet-4-5"),
        base_url="https://api.anthropic.com/v1/messages",
        api_key_env="ANTHROPIC_API_KEY",
        max_tokens=4096,
    )


def _deepseek_api() -> ModelSpec:
    return ModelSpec(
        alias="deepseek",
        family="deepseek",
        transport="api",
        provider="openai_compat",
        model=_env("DEEPSEEK_MODEL", "deepseek-chat"),
        base_url=_env("DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1/chat/completions"),
        api_key_env="DEEPSEEK_API_KEY",
        temperature=0.2,
        max_tokens=4096,
    )


def _gemini_api() -> ModelSpec:
    return ModelSpec(
        alias="gemini",
        family="google",
        transport="api",
        provider="gemini",
        model=_env("GEMINI_MODEL", "gemini-2.5-flash"),
        base_url="https://generativelanguage.googleapis.com/v1beta/models",
        api_key_env="GEMINI_API_KEY",
        temperature=0.4,
        max_tokens=8192,
    )


def _agy_spec(
    alias: str, family: str, default_model: str, model_env: str
) -> ModelSpec:
    """agy = Antigravity CLI，一个 harness 里同时提供 Gemini / Claude / GPT。

    - 不读 stdin，所以 prompt 走临时文件
    - --mode plan 为只读模式，配 --dangerously-skip-permissions 才能在
      headless 下读取该文件（plan 模式本身不允许写文件）
    - --output-format json 的正文在 response 字段
    """
    return ModelSpec(
        alias=alias,
        family=family,
        transport="cli",
        cli_command=(
            resolve_cli("agy"),
            "--mode", "plan",
            "--dangerously-skip-permissions",
            "--output-format", "json",
        ),
        cli_prompt_mode="file",
        cli_prompt_flag="-p",
        cli_system_flag="",
        cli_output_mode="json_result",
        cli_result_field="response",
        cli_model_flag="--model",
        cli_model=_env(model_env, default_model),
        cli_timeout=900,
    )


def _gemini_cli() -> ModelSpec:
    return _agy_spec("gemini", "google", "gemini-3.8-flash-high", "GEMINI_MODEL")


def _sonnet_cli() -> ModelSpec:
    return _agy_spec("sonnet", "anthropic", "claude-sonnet-4-6", "SONNET_MODEL")


def _opus_cli() -> ModelSpec:
    return _agy_spec("opus", "anthropic", "claude-opus-4-6-thinking", "OPUS_MODEL")


def _gpt_cli() -> ModelSpec:
    return _agy_spec("gpt", "openai", "gpt-oss-120b-medium", "GPT_MODEL")


OLLAMA_URL = "http://127.0.0.1:11434"


def local_specs() -> dict[str, ModelSpec]:
    """本机跑的文字模型：LOCAL_MODEL=qwen3:8b，多个用逗号分开，别名是 local、local2…

    LOCAL_BASE_URL 指向 Ollama（默认）或任何兼容 OpenAI 接口的程序，如 LM Studio。
    """
    names = [n.strip() for n in _env("LOCAL_MODEL").split(",") if n.strip()]
    base = _env("LOCAL_BASE_URL", OLLAMA_URL).rstrip("/")
    openai = base.endswith("/v1")
    try:
        context = max(2048, int(_env("LOCAL_CONTEXT", "16384")))
    except ValueError:
        context = 16384
    specs = {}
    for number, name in enumerate(names[:4], start=1):
        alias = "local" if number == 1 else f"local{number}"
        specs[alias] = ModelSpec(
            alias=alias,
            # 同一系列的模型容易犯同样的错，按系列算厂家
            family=re.split(r"[^a-z]", name.rsplit("/", 1)[-1].lower())[0] or "local",
            transport="api",
            provider="openai_compat" if openai else "ollama",
            model=name,
            base_url=base + ("/chat/completions" if openai else "/api/chat"),
            max_tokens=4096,
            context_tokens=context,
        )
    return specs


_AVAILABLE = {
    ("claude", "cli"): _claude_cli,
    ("claude", "api"): _claude_api,
    ("codex", "cli"): _codex_cli,
    ("deepseek", "cli"): _deepseek_cli,
    ("deepseek", "api"): _deepseek_api,
    ("gemini", "cli"): _gemini_cli,
    ("sonnet", "cli"): _sonnet_cli,
    ("opus", "cli"): _opus_cli,
    ("gpt", "cli"): _gpt_cli,
    ("gemini", "api"): _gemini_api,
}

# 默认传输方式。哪些真能用因人而异，由 `setup` 实测后写进 .env
_DEFAULT_TRANSPORT = {
    "claude": "cli",
    "codex": "cli",
    "deepseek": "cli",
    "gemini": "cli",
    "sonnet": "cli",
    "opus": "cli",
    "gpt": "cli",
}


def build_models() -> dict[str, ModelSpec]:
    """必须在 load_dotenv 之后调用。"""
    models: dict[str, ModelSpec] = {}
    for alias, default in _DEFAULT_TRANSPORT.items():
        transport = _env(f"{alias.upper()}_TRANSPORT", default).lower()
        factory = _AVAILABLE.get((alias, transport))
        if factory is None:
            factory = _AVAILABLE[(alias, default)]
        models[alias] = factory()
    models.update(local_specs())
    return models

# 这两个角色可以填几个模型（逗号分隔），各看各的，再由程序合并
MULTI_ROLES = ("skeptic", "reviewer")


def aliases_of(value: str) -> list[str]:
    """"codex,deepseek" -> ["codex", "deepseek"]"""
    return list(dict.fromkeys(a.strip() for a in value.replace("，", ",").split(",") if a.strip()))


# 角色 -> 模型别名，可用 ROLE_<角色>=<别名> 覆盖
_DEFAULT_ROLES = {
    "scout": "deepseek",
    "architect": "claude",
    "implementer": "deepseek",
    "skeptic": "gemini",
    "tester": "deepseek",
    "host": "deepseek",
    "judge": "claude",
}


def build_roles() -> dict[str, str]:
    """必须在 load_dotenv 之后调用。"""
    return {name: _env(f"ROLE_{name.upper()}", alias) for name, alias in _DEFAULT_ROLES.items()}


# 执行阶段的角色单独放：discuss 会检查 build_roles() 里的每个角色，
# 混在一起的话，执行角色不可用也会让讨论启动不了。
_DEFAULT_EXEC_ROLES = {
    "splitter": "claude",
    "coder": "deepseek",
    "reviewer": "claude",
}


def build_exec_roles() -> dict[str, str]:
    """必须在 load_dotenv 之后调用。"""
    return {
        name: _env(f"ROLE_{name.upper()}", alias)
        for name, alias in _DEFAULT_EXEC_ROLES.items()
    }


def suggest_roles(available: dict[str, ModelSpec]) -> dict[str, str]:
    """按这台机器实际可用的模型分配角色。

    原则：两家各提方案、互相挑错，每个方案都有另一家来挑；验收的和写代码的不同厂家，
    有几家就用几家（最多两家）。只有一家可用时退化为全部用它，由调用方提示用户。
    """
    if not available:
        return {}

    def pick(order: list[str], avoid: set[str] = frozenset()) -> str | None:
        for alias in order:
            if alias in available and available[alias].family not in avoid:
                return alias
        return None

    def family(alias: str) -> str:
        return available[alias].family

    # 本地模型水平差别很大，只有没别的可用时才自动分配
    local = [a for a in available if a.startswith("local")]
    worker = pick(["deepseek", "gemini", "gpt", "codex", "sonnet", "claude", "opus", *local])
    assert worker is not None
    skeptic = (
        pick(
            ["gemini", "codex", "gpt", "claude", "sonnet", "opus", "deepseek", *local],
            {family(worker)},
        )
        or worker
    )
    # 有第三家就让它裁决；没有则与挑错方同源，宁可多认反例也不漏问题
    third = pick(
        ["claude", "codex", "opus", "sonnet", "deepseek", "gemini", "gpt"],
        {family(worker), family(skeptic)},
    )
    judge = third or skeptic
    architect = third or skeptic  # 和 implementer 不同厂家，两家都提方案
    roles = {
        "scout": worker,
        "architect": architect,
        "implementer": worker,
        "skeptic": ",".join(dict.fromkeys([skeptic, third or worker])),
        "tester": worker,
        "host": worker,
        "judge": judge,
        "splitter": judge,
    }
    writable = {a for a, spec in available.items() if spec.can_write}
    coder = next((a for a in ["deepseek", "claude", "codex"] if a in writable), None)
    if coder:
        roles["coder"] = coder
        order = ["codex", "claude", "opus", "sonnet", "gemini", "gpt", "deepseek"]
        first = pick(order, {family(coder)})
        second = pick(order, {family(coder), family(first)}) if first else None
        roles["reviewer"] = ",".join(a for a in (first, second) if a) or coder
    return roles
