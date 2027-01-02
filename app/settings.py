"""无人值守设置：每台电脑各自决定哪些步骤可以不问人。默认全部关闭。

只能由人在界面或终端里打开，见 AGENTS.md。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from .config import runtime_dir

# 名称 -> 说明。界面和命令行都用这里的文字
OPTIONS = {
    "approve": "自动确认任务清单和素材清单",
    "remote_code": "自动运行其他电脑写的代码（检查命令会在这台电脑上执行它）",
    "fallback_local": "其他电脑失联或失败时，改由这台的模型完成",
    "export_assets": "素材自动选第一张合格的，并复制进项目",
    "accept_ask": "自动同意：用这台的模型回答问题",
    "accept_code": "自动同意：用这台的模型替其他电脑改代码",
    "accept_asset": "自动同意：用这台电脑生成图片和音频",
    "accept_task": "自动同意：在这台登记的仓库里领任务干活",
    "rejoin": "断线或重开后自动回到房间，并恢复共享",
}
# 只对当前房间有效的声明，不属于无人值守，界面单独显示
OWN_DEVICES = "own_devices"
ACCEPT_GROUP = {"ask": "ask", "code": "code", "image": "asset", "audio": "asset", "task": "task"}


def _file(home: Path | None) -> Path:
    return (home or runtime_dir()) / "settings.json"


def load(home: Path | None = None) -> dict[str, bool]:
    try:
        data = json.loads(_file(home).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    return {name: isinstance(data, dict) and data.get(name) is True for name in (*OPTIONS, OWN_DEVICES)}


def save(changes: dict[str, Any], home: Path | None = None) -> dict[str, bool]:
    current = load(home)
    for name, value in changes.items():
        if name not in current or not isinstance(value, bool):
            raise ValueError(f"没有这个设置: {name}")
        current[name] = value
    path = _file(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return current


def enabled(name: str, home: Path | None = None) -> bool:
    return load(home)[name]
