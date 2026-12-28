"""图形界面：只在本机能打开的网页。"""
from __future__ import annotations

import hmac
import json
import os
import secrets
import socketserver
import subprocess
import sys
import threading
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .config import build_models, build_roles, runtime_dir
from .node import Node
from .room import DEFAULT_PORT, RoomError

ROOT = Path(__file__).resolve().parent.parent
PAGE = Path(__file__).resolve().parent / "web" / "index.html"
ROLES = ("architect", "implementer", "skeptic", "tester", "judge")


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
                if not self._local() or not hmac.compare_digest(token.encode(), gui.token.encode()):
                    return self._send(403, b"{}", "application/json")
                try:
                    size = min(int(self.headers.get("Content-Length") or 0), 1_000_000)
                    data = gui.handle(self.path, json.loads(self.rfile.read(size) or b"{}"))
                    code = 200
                except (RoomError, OSError) as exc:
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
                    f"style-src 'nonce-{nonce}'; base-uri 'none'; form-action 'none'",
                )
                self.end_headers()
                self.wfile.write(body)

        # 检测本机模型较慢，只在启动时做一次
        self.models = [a for a, s in build_models().items()
                       if (s.cli_available() if s.is_cli else s.api_key)]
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
            return {**node.state(), "roles": build_roles(), "role_names": ROLES,
                    "models": self.models}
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
            node.leave()
        elif path == "/kick":
            node.kick(str(body["member"]))
        elif path == "/share":
            node.set_shared(str(body["alias"]), bool(body["on"]))
        elif path == "/limit":
            node.limit = max(0, min(int(body["limit"]), 1000))
        elif path == "/auto":
            node.set_auto_accept(bool(body["on"]))
        elif path == "/progress":
            node.share_progress = bool(body["on"])
        elif path == "/decide":
            node.decide(str(body["job"]), str(body["choice"]))
        elif path == "/material":
            job = next((j for j in node.incoming if j.id == body["job"]), None)
            return {"text": f"{job.system}\n\n{job.user}" if job else ""}
        elif path == "/open":
            self._open(str(body["session"]))
        elif path == "/discuss":
            self._discuss(body)
        elif path == "/quit":
            self.stop.set()
        else:
            raise RoomError("没有这个操作")
        return {}

    def _open(self, session: str) -> None:
        """只打开进度列表里已有的会话。"""
        if session not in [t["session"] for t in self.node.state()["tasks"]]:
            raise RoomError("找不到这个任务")
        folder = Path(session)
        for name in ("result.md", "plan.html"):
            if (folder / name).is_file():
                folder = folder / name
                break
        if sys.platform == "win32":
            os.startfile(folder)  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(folder)])

    def _discuss(self, body: dict[str, Any]) -> None:
        repo = Path(str(body["repo"]).strip().strip('"')).expanduser()
        text = str(body["text"]).strip()
        if not text:
            raise RoomError("请写需求")
        if not repo.is_absolute() or not repo.is_dir():
            raise RoomError("请填写代码文件夹的完整路径")
        argv = [sys.executable, "-m", "app.cli", "discuss", "--repo", str(repo),
                "--rounds", str(max(1, min(int(body.get("rounds") or 3), 6)))]
        for role, alias in dict(body.get("roles") or {}).items():
            if role in ROLES and alias:
                argv += ["--role", f"{role}={alias}"]
        folder = runtime_dir() / "requests"
        folder.mkdir(parents=True, exist_ok=True)
        name = secrets.token_hex(6)
        (folder / f"{name}.md").write_text(text, encoding="utf-8")
        argv += ["--file", str(folder / f"{name}.md")]
        with (folder / f"{name}.log").open("wb") as log:
            proc = subprocess.Popen(
                argv, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        try:  # 参数或模型配置有问题会立刻退出，这时还没有进度可看
            code = proc.wait(4)
        except subprocess.TimeoutExpired:
            return
        if code:
            output = (folder / f"{name}.log").read_text(encoding="utf-8", errors="replace")
            raise RoomError(output.strip()[-600:] or "讨论没能启动")

    def close(self) -> None:
        self.node.leave()
        self.server.shutdown()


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
