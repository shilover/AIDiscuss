"""讨论和执行的进度：写进会话目录的 progress.json，界面和联机成员从这里看。"""
from __future__ import annotations

import json
import os
import threading
import time
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from .config import runtime_dir

PROGRESS_FILE = "progress.json"
BEAT = 5.0
STALE_AFTER = 20.0  # 这么久没更新，说明进程已经不在了


_stage: ContextVar[dict[str, Any] | None] = ContextVar("stage", default=None)


class Progress:
    """写失败只影响显示，不能影响正在做的事，所以这里吞掉 OSError。"""

    def __init__(self, session: Path, kind: str, title: str) -> None:
        self.path = session / PROGRESS_FILE
        self.lock = threading.Lock()
        self.data: dict[str, Any] = {
            "kind": kind, "title": title[:80], "status": "running",
            "started": time.time(), "updated": time.time(), "message": "", "stages": [],
        }
        self.closed = threading.Event()
        _remember(session)
        self._save()
        threading.Thread(target=self._beat, daemon=True).start()

    def _beat(self) -> None:
        while not self.closed.wait(BEAT):
            with self.lock:
                self._save()

    def _save(self) -> None:
        self.data["updated"] = time.time()
        tmp = self.path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(self.data, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError:
            pass

    def stage(self, name: str) -> None:
        stage = {"name": name[:40], "steps": []}
        _stage.set(stage)
        with self.lock:
            self.data["stages"].append(stage)
            self._save()

    def begin(self, name: str, agent: str = "") -> dict[str, Any]:
        """开始一步，返回的对象交给 end。"""
        step = {"name": name[:40], "agent": agent, "state": "running",
                "started": time.time(), "seconds": 0, "note": ""}
        with self.lock:
            if not self.data["stages"]:
                self.data["stages"].append({"name": "", "steps": []})
            # 几个任务同时进行时，各自记到自己的阶段里
            mine = next((s for s in self.data["stages"] if s is _stage.get()), None)
            (mine or self.data["stages"][-1])["steps"].append(step)
            self._save()
        return step

    def end(self, step: dict[str, Any], ok: bool = True, note: str = "") -> None:
        with self.lock:
            step["state"] = "done" if ok else "failed"
            step["seconds"] = round(time.time() - step["started"])
            step["note"] = " ".join(note.split())[:200]
            self._save()

    def finish(self, status: str, message: str = "") -> None:
        """status: done | attention | failed"""
        if self.closed.is_set():
            return
        self.closed.set()
        with self.lock:
            self.data.update(status=status, message=" ".join(message.split())[:300])
            for stage in self.data["stages"]:
                for step in stage["steps"]:
                    if step["state"] == "running":
                        step["state"] = "failed"
            self._save()


class _Silent(Progress):
    """没有开始记录时的占位，调用方不用判断。"""

    def __init__(self) -> None:
        self.data = {"stages": []}
        self.lock = threading.Lock()
        self.closed = threading.Event()

    def _save(self) -> None:
        pass


current: Progress = _Silent()


def start(session: Path, kind: str, title: str) -> Progress:
    global current
    from .remote import set_title  # 联机请求上显示的标题

    set_title(title)
    current.finish("done")
    current = Progress(session, kind, title)
    return current


def _recent_file() -> Path:
    return runtime_dir() / "recent.json"


def _remember(session: Path) -> None:
    """记下最近的会话目录，用 --out 放在别处的也能在界面里看到。"""
    try:
        recent = [p for p in read_recent() if p != str(session.resolve())]
        _recent_file().parent.mkdir(parents=True, exist_ok=True)
        _recent_file().write_text(
            json.dumps([str(session.resolve()), *recent][:20], ensure_ascii=False), encoding="utf-8"
        )
    except OSError:
        pass


def read_recent() -> list[str]:
    try:
        data = json.loads(_recent_file().read_text(encoding="utf-8"))
        return [str(p) for p in data] if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def load_tasks(limit: int = 8) -> list[dict[str, Any]]:
    """最近的任务进度，最新的在前。"""
    tasks = []
    for name in read_recent():
        try:
            data = json.loads((Path(name) / PROGRESS_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if data["status"] == "running" and time.time() - data["updated"] > STALE_AFTER:
            data.update(status="failed", message="已经停止运行，可以接着跑")
        data["session"] = name
        tasks.append(data)
        if len(tasks) >= limit:
            break
    return tasks
