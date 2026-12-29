"""图形界面：只在本机能打开的网页。"""
from __future__ import annotations

import base64
import hmac
import json
import os
import secrets
import shutil
import socketserver
import subprocess
import sys
import threading
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import assets, execute, settings
from .cluster import Workspace
from .config import MULTI_ROLES, build_exec_roles, build_models, build_roles, runtime_dir
from .llm import LLMError
from .patch import PatchError
from .node import Node
from .room import DEFAULT_PORT, RoomError

ROOT = Path(__file__).resolve().parent.parent
PAGE = Path(__file__).resolve().parent / "web" / "index.html"
ROLES = ("architect", "implementer", "skeptic", "tester", "judge")
EXEC_ROLES = ("coder", "reviewer")  # 选了"讨论并写好代码"才用到


class _LocalServer(ThreadingHTTPServer):
    def server_bind(self) -> None:
        socketserver.TCPServer.server_bind(self)  # 跳过域名反查
        self.server_name, self.server_port = "127.0.0.1", self.server_address[1]


class Gui:
    def __init__(self, node: Node) -> None:
        self.node = node
        self.token = secrets.token_urlsafe(24)
        self.stop = threading.Event()
        gui = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def _local(self) -> bool:
                # 防止别的网页借域名解析访问到这里
                return self.headers.get("Host") == f"127.0.0.1:{gui.port}"

            def do_GET(self) -> None:  # noqa: N802
                if not self._local() or self.path != "/":
                    return self._send(404, b"", "text/plain")
                nonce = secrets.token_urlsafe(12)
                page = PAGE.read_text(encoding="utf-8").replace("{{nonce}}", nonce)
                self._send(200, page.encode(), "text/html; charset=utf-8", nonce)

            def do_POST(self) -> None:  # noqa: N802
                token = self.headers.get("X-Token") or ""
                try:  # 先读完再决定，否则拒绝时连接会被直接掐断，对方看不到状态码
                    size = max(0, min(int(self.headers.get("Content-Length") or 0), 1_000_000))
                except ValueError:
                    size = 0
                raw = self.rfile.read(size)
                if not self._local() or not hmac.compare_digest(token.encode(), gui.token.encode()):
                    return self._send(403, b"{}", "application/json")
                try:
                    data = gui.handle(self.path, json.loads(raw or b"{}"))
                    code = 200
                except (RoomError, OSError, LLMError, PatchError, execute.ExecuteError,
                        execute.GitError) as exc:
                    code, data = 400, {"error": str(exc)}
                except (ValueError, TypeError, KeyError):
                    code, data = 400, {"error": "填写的内容不对"}
                self._send(code, json.dumps(data, ensure_ascii=False).encode(), "application/json")

            def _send(self, code: int, body: bytes, kind: str, nonce: str = "") -> None:
                self.send_response(code)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header(
                    "Content-Security-Policy",
                    f"default-src 'none'; connect-src 'self'; script-src 'nonce-{nonce}'; "
                    f"style-src 'nonce-{nonce}'; img-src blob:; media-src blob:; base-uri 'none'; form-action 'none'",
                )
                self.end_headers()
                self.wfile.write(body)

        # 检测本机模型较慢，只在启动时做一次
        found = {a: s for a, s in build_models().items() if s.ready}
        self.models = list(found)
        self.writers = [a for a, s in found.items() if s.can_write]
        tested = os.environ.get("AIDISCUSS_WORKING_MODELS", "").split(",")
        self.models = [a for a in self.models if a in tested] or self.models
        self.server = _LocalServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}/#{self.token}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def handle(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        node = self.node
        if path == "/state":
            state = node.state()
            for task in state["tasks"]:
                task["actions"] = _actions(task)
            return {**state, "roles": {**build_roles(), **build_exec_roles()},
                    "role_names": ROLES, "exec_roles": EXEC_ROLES, "multi_roles": MULTI_ROLES,
                    "models": self.models, "writers": self.writers,
                    "options": settings.OPTIONS}
        if path == "/host":
            port = int(body.get("port") or DEFAULT_PORT)
            if not 0 < port < 65536:
                raise ValueError
            node.host(str(body["name"]), port, str(body.get("extra") or ""))
        elif path == "/join":
            node.join(str(body["code"]), str(body["name"]), str(body.get("address") or ""))
        elif path == "/invite":
            return {"code": node.invite()}
        elif path == "/leave":
            node.quit_room()
        elif path == "/kick":
            node.kick(str(body["member"]))
        elif path == "/share":
            node.set_shared(str(body["alias"]), bool(body["on"]))
        elif path == "/limit":
            node.set_limit(int(body["limit"]))
        elif path == "/settings":
            node.change_settings({str(body["name"]): body["on"]})
        elif path == "/progress":
            node.share_progress = bool(body["on"])
        elif path == "/decide":
            node.decide(str(body["job"]), str(body["choice"]))
        elif path == "/material":
            job = next((j for j in node.incoming if j.id == body["job"]), None)
            return {"text": f"{job.system}\n\n{job.user}" if job else ""}
        elif path == "/open":
            self._open(str(body["session"]))
        elif path == "/start":
            self._start(body)
        elif path == "/workspace":
            node.add_workspace(Workspace(
                str(body["name"]).strip(), str(body["repo"]).strip().strip('"'), str(body["coder"]),
                str(body.get("remote") or "origin").strip(), _lines(body.get("checks")),
                _lines(body.get("setup"))))
        elif path == "/workspace-remove":
            node.drop_workspace(str(body["name"]))
        elif path in ("/plan", "/approve", "/diff", "/approve-code", "/continue", "/assets",
                      "/asset-file", "/asset-pick", "/asset-redo", "/asset-export"):
            return self._session(path, self._known(str(body["session"])), body)
        elif path == "/quit":
            self.stop.set()
        else:
            raise RoomError("没有这个操作")
        return {}

    def _open(self, session: str) -> None:
        folder = self._known(session)
        for name in ("result.md", "plan.html"):
            if (folder / name).is_file():
                folder = folder / name
                break
        if sys.platform == "win32":
            os.startfile(folder)  # type: ignore[attr-defined]
        else:
            opener = "open" if sys.platform == "darwin" else "xdg-open"
            if not shutil.which(opener):  # 没有桌面的 Linux
                raise RoomError(f"这台电脑没有桌面程序，请自己打开：{folder}")
            subprocess.Popen([opener, str(folder)])

    def _known(self, session: str) -> Path:
        """只处理进度列表里已有的会话。"""
        if session not in [t["session"] for t in self.node.state()["tasks"]]:
            raise RoomError("找不到这个任务")
        return Path(session)

    def _session(self, path: str, folder: Path, body: dict[str, Any]) -> dict[str, Any]:
        """确认清单、看改动、挑素材。这些都由人在界面里点。"""
        art = (folder / assets.ASSETS_FILE).is_file()
        source = folder / (assets.ASSETS_FILE if art else execute.TASKS_FILE)
        if path == "/plan":
            # 从 json 重新生成再显示，保证看到的就是会执行的
            digest = execute._sha256(source)
            if art:
                assets.write_assets_md(folder)
                text, questions = (folder / assets.ASSETS_MD).read_text(encoding="utf-8"), []
            else:
                payload = execute._read_json(source)
                execute.write_tasks_md(folder, payload)
                text = (folder / execute.TASKS_MD).read_text(encoding="utf-8")
                questions = [q["q"] for q in payload["questions"]]
            return {"text": text, "questions": questions, "digest": digest}
        if path == "/approve":
            if body.get("digest") != execute._sha256(source):
                raise RoomError("清单在你看的时候又变了，请重新打开看一遍")
            if art:
                assets.approve_assets(folder, ask=lambda text: "yes")
            else:
                answers = iter([str(a) for a in body.get("answers") or []])
                execute.approve_session(
                    folder, ask=lambda text: "yes" if "输入 yes" in text else next(answers, ""),
                    by="界面点击")
            self._continue(folder)
        elif path == "/diff":
            state = execute._read_json(folder / execute.EXEC_STATE_FILE)
            return {"items": [
                {"task": name, "sha256": info["pending"]["sha256"],
                 "text": (folder / execute.LOG_DIR / info["pending"]["file"]).read_text(encoding="utf-8")}
                for name, info in state["tasks"].items() if info["status"] == "waiting"]}
        elif path == "/approve-code":
            file = folder / execute.CODE_APPROVALS
            known = execute._read_json(file) if file.is_file() else {}
            known.update({str(k): str(v) for k, v in dict(body["approved"]).items()})
            execute._write_json(file, known)
            self._continue(folder)
        elif path == "/continue":
            self._continue(folder)
        elif path == "/assets":
            return assets.view(folder)
        elif path == "/asset-file":
            names = [f["name"] for i in assets.view(folder)["items"] for f in i["files"]]
            if body["name"] not in names:
                raise RoomError("没有这个文件")
            data = (folder / assets.FOLDER / body["name"]).read_bytes()
            return {"data": base64.b64encode(data).decode()}
        elif path == "/asset-pick":
            assets.choose(folder, str(body["item"]), str(body["name"]))
        elif path == "/asset-redo":
            self._spawn(["assets", "make", "--session", str(folder), "--only", str(body["item"]),
                         "--note", str(body.get("note") or "")[:500]])
        elif path == "/asset-export":
            return {"lines": assets.export_assets(folder, overwrite=bool(body.get("overwrite")))}
        return {}

    def _continue(self, folder: Path) -> None:
        if (folder / assets.ASSETS_FILE).is_file():
            self._spawn(["assets", "make", "--session", str(folder)])
        else:
            self._spawn(["execute", "--session", str(folder)])

    def _start(self, body: dict[str, Any]) -> None:
        mode = str(body.get("mode") or "discuss")
        repo = Path(str(body["repo"]).strip().strip('"')).expanduser()
        text = str(body["text"]).strip()
        if not text:
            raise RoomError("请写需求")
        if not repo.is_absolute() or not repo.is_dir():
            raise RoomError("请填写代码文件夹的完整路径")
        if mode == "assets":
            argv = ["assets", "plan", "--repo", str(repo)]
        else:
            argv = ["run" if mode == "all" else "discuss", "--repo", str(repo),
                    "--rounds", str(max(1, min(int(body.get("rounds") or 2), 6)))]
            for role, alias in dict(body.get("roles") or {}).items():
                if alias and (role in ROLES or (mode == "all" and role in EXEC_ROLES)):
                    argv += ["--role", f"{role}={alias}"]
        if mode == "all":
            checks = _lines(body.get("checks"))
            for item in checks:
                argv += ["--check", item]
            for item in _lines(body.get("setup")):
                argv += ["--setup", item]
            if not checks:
                argv.append("--no-check")
            if body.get("team"):
                argv += ["--team", "auto"]
                if str(body.get("remote") or "").strip():
                    argv += ["--remote", str(body["remote"]).strip()]
        folder = runtime_dir() / "requests"
        folder.mkdir(parents=True, exist_ok=True)
        file = folder / f"{secrets.token_hex(6)}.md"
        file.write_text(text, encoding="utf-8")
        self._spawn([*argv, "--file", str(file)])

    def _spawn(self, args: list[str]) -> None:
        """在后台运行命令。命令里没有人可问，需要人的步骤会停下来等界面。"""
        folder = runtime_dir() / "requests"
        folder.mkdir(parents=True, exist_ok=True)
        name = secrets.token_hex(6)
        argv = [sys.executable, "-m", "app.cli", *args]
        with (folder / f"{name}.log").open("wb") as log:
            proc = subprocess.Popen(
                argv, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                start_new_session=os.name != "nt",  # 在终端里按 Ctrl+C 关界面时，任务不受影响
            )
        try:  # 参数或模型配置有问题会立刻退出，这时还没有进度可看
            code = proc.wait(4)
        except subprocess.TimeoutExpired:
            return
        if code and code != 4:
            output = (folder / f"{name}.log").read_text(encoding="utf-8", errors="replace")
            raise RoomError(output.strip()[-600:] or "没能启动")

    def close(self) -> None:
        self.node.shutdown()
        self.server.shutdown()


def _lines(value: Any) -> tuple[str, ...]:
    return tuple(line.strip() for line in str(value or "").splitlines() if line.strip())


def _actions(task: dict[str, Any]) -> list[str]:
    """这个任务现在需要人做什么。"""
    if task["status"] == "running":
        return []
    folder = Path(task["session"])
    try:
        if (folder / assets.ASSETS_FILE).is_file():
            found = assets.view(folder)
            if not found["approved"]:
                return ["plan"]
            short = any(len(i["files"]) < i["variants"] for i in found["items"])
            return ["assets", *(["continue"] if short else [])]
        if not (folder / execute.TASKS_FILE).is_file():
            return []
        if (folder / execute.EXEC_STATE_FILE).is_file():
            status = execute._read_json(folder / execute.EXEC_STATE_FILE)["status"]
            return ["code"] if status == "waiting" else [] if status == "done" else ["continue"]
        return ["continue"] if (folder / execute.APPROVAL_FILE).is_file() else ["plan"]
    except (OSError, ValueError, KeyError):
        return []


def _running() -> str:
    """已经开着界面的话返回它的网址。"""
    try:
        url = json.loads((runtime_dir() / "gui.json").read_text(encoding="utf-8"))["url"]
        base, _, token = url.partition("#")
        request = urllib.request.Request(base + "state", b"{}", {"X-Token": token})
        with urllib.request.urlopen(request, timeout=2) as reply:
            return url if reply.status == 200 else ""
    except (OSError, ValueError, KeyError):
        return ""


def run_gui(show: Any, open_browser: bool = True) -> None:
    existing = _running()
    if existing:
        show(f"界面已经开着：{existing}")
        if open_browser:
            webbrowser.open(existing)
        return
    gui = Gui(Node())
    gui.node.resume()
    marker = runtime_dir() / "gui.json"
    marker.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        json.dump({"url": gui.url}, file)
    show(f"界面：{gui.url}")
    show("关掉这个窗口就会离开房间。")
    if open_browser:
        webbrowser.open(gui.url)
    try:
        while not gui.stop.wait(0.5):
            pass
    except KeyboardInterrupt:
        pass
    finally:
        gui.close()
        marker.unlink(missing_ok=True)
