"""联机房间：一台电脑开房间，其他人连它，由它转发请求。

- 走 TCP 上的 HTTPS。证书是开房时临时生成的，指纹写在邀请码里，客户端只认这个指纹。
- 只有开房的人需要能被连到；多人时也不用互相直连。
- 房主会经手所有请求，能看到内容。加密防的是房间以外的人。
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import re
import secrets
import socket
import socketserver
import ssl
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

DEFAULT_PORT = 8765
PROTOCOL = 1
MAX_BODY = 4_000_000
MAX_MEMBERS = 16
OFFLINE_AFTER = 12.0       # 多久没有同步算离线
OFFER_TIMEOUT = 10.0       # 交出去没确认收到，就重新排队
ABANDONED_AFTER = 75.0     # 请求方这么久没来问结果，当作不要了（要比它的断网宽限长）
PICKUP_TIMEOUT = 900.0     # 等对方批准并开始的上限
# 每类请求开始后的上限。ask 回答问题，code 回传改好的文件，image / audio 生成素材，
# task 在对方自己的仓库里完成一个任务
RUN_TIMEOUT = {"ask": 1200.0, "code": 1200.0, "image": 1800.0, "audio": 3600.0, "task": 10800.0}
KINDS = tuple(RUN_TIMEOUT)
CHUNK = 1_000_000          # 传文件时每块的字节数
MAX_FILES = 120_000_000    # 整个房间暂存文件的上限
KEEP_FINISHED = 300.0      # 结果保留多久，断线后还能再取
MAX_PENDING = 24           # 每人同时在等的请求数


class RoomError(RuntimeError):
    """房间相关的、可以直接给用户看的问题。"""


# ---------------------------------------------------------------- 邀请码


@dataclass(frozen=True)
class Invite:
    hosts: tuple[str, ...]
    port: int
    key: str
    fingerprint: str  # 证书 SHA-256 的十六进制

    def encode(self) -> str:
        raw = json.dumps(
            [PROTOCOL, list(self.hosts), self.port, self.key,
             _b64(bytes.fromhex(self.fingerprint))],
            separators=(",", ":"),
        )
        return "AID-" + _b64(raw.encode())

    @staticmethod
    def decode(text: str) -> "Invite":
        text = "".join(text.split())  # 聊天软件可能插入换行
        try:
            if not text.startswith("AID-"):
                raise ValueError
            version, hosts, port, key, print_ = json.loads(_unb64(text[4:]))
            if version != PROTOCOL:
                raise RoomError("邀请码的版本不同，请双方都更新到同一版本")
            fingerprint = _unb64(print_).hex()
            if len(fingerprint) != 64 or not isinstance(key, str) or not 0 < port < 65536:
                raise ValueError
            return Invite(tuple(str(h) for h in hosts), int(port), key, fingerprint)
        except (ValueError, TypeError, binascii.Error) as exc:
            raise RoomError("邀请码不完整或格式不对，请重新复制") from exc


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


# 容器和虚拟机的内部网卡，别的电脑连不到
_INTERNAL = re.compile(r"(docker|br-|veth|virbr|vmnet|vboxnet|bridge)")


def _parse_interfaces(text: str) -> set[str]:
    """从 `ip -o addr` 或 `ifconfig` 的输出里取地址。"""
    found: set[str] = set()
    name = ""
    for line in text.splitlines():
        header = re.match(r"(?:\d+:\s+)?([\w.\-]+?)(?:@\S+)?(?::\s|\s+inet)", line)
        if header:
            name = header.group(1)
        if not _INTERNAL.match(name):
            found.update(re.findall(r"\binet6? (?:addr:)?([0-9a-fA-F.:]+)", line))
    return found


def _interface_addresses() -> set[str]:
    if os.name == "nt":  # Windows 上查主机名就能拿到所有网卡的地址
        try:
            return {item[4][0].split("%")[0]
                    for item in socket.getaddrinfo(socket.gethostname(), None)}
        except OSError:
            return set()
    # macOS 查自己的主机名可能要等半分钟，Linux 往往只得到 127.0.1.1，所以直接看网卡
    for command in (["ip", "-o", "addr"], ["ifconfig"]):
        try:
            done = subprocess.run(command, capture_output=True, timeout=5, check=True)
        except (OSError, subprocess.SubprocessError):
            continue
        return _parse_interfaces(done.stdout.decode("utf-8", "replace"))
    return set()


def local_addresses() -> list[str]:
    """这台电脑可能被别人连到的地址：公网和虚拟局域网在前，普通局域网在后。"""
    found = _interface_addresses()
    for family, target in ((socket.AF_INET, "192.0.2.1"), (socket.AF_INET6, "2001:db8::1")):
        try:  # 不会真的发包，只是让系统选出口网卡
            with socket.socket(family, socket.SOCK_DGRAM) as probe:
                probe.connect((target, 9))
                found.add(probe.getsockname()[0].split("%")[0])
        except OSError:
            continue
    ranked: list[tuple[int, str]] = []
    for text in found:
        try:
            ip = ipaddress.ip_address(text)
        except ValueError:
            continue
        if ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast:
            continue
        shared = ip.version == 4 and ip in ipaddress.ip_network("100.64.0.0/10")
        rank = 0 if ip.is_global and ip.version == 4 else 1 if shared else 2 if ip.version == 4 else 3
        ranked.append((rank, text))
    return [text for _, text in sorted(ranked)][:6]


def make_certificate() -> tuple[bytes, str]:
    """临时自签证书，返回 (PEM 证书 + 私钥, 指纹)。"""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "aidiscuss-room")])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=2))
        .not_valid_after(now + timedelta(days=365))
        .sign(key, hashes.SHA256())
    )
    pem = cert.public_bytes(serialization.Encoding.PEM) + key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    der = cert.public_bytes(serialization.Encoding.DER)
    return pem, hashlib.sha256(der).hexdigest()


ALIAS = r"[a-z0-9_-]{1,20}"


def clean_text(value: Any, limit: int) -> str:
    return re.sub(r"[\x00-\x1f\x7f]+", " ", str(value)).strip()[:limit]


def clean_name(name: str) -> str:
    """成员名会显示给所有人，也用在 名字/模型 这种写法里。"""
    name = re.sub(r"[\x00-\x1f\x7f/\\=,<>]+", " ", str(name)).strip()[:20].strip()
    return name or "未命名"


# ---------------------------------------------------------------- 房间状态


@dataclass
class Member:
    id: str
    name: str
    token: str
    client: str
    host: bool = False
    seen: float = 0.0
    agents: list[dict[str, Any]] = field(default_factory=list)
    tasks: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class Job:
    id: str
    sender: str
    target: str
    agent: str
    role: str
    title: str
    system: str
    user: str
    kind: str = "ask"
    # queued -> offered(已交出，等确认收到) -> waiting(等对方批准) -> running -> done | error
    state: str = "queued"
    text: str = ""
    created: float = 0.0
    changed: float = 0.0
    asked: float = 0.0  # 请求方最近一次来问的时间
    files: dict[str, bytearray] = field(default_factory=dict)  # 执行方传回的文件


class Room:
    """房间的全部状态。所有方法线程安全；clock 可替换，方便测试超时。"""

    def __init__(self, clock: Callable[[], float] = time.monotonic, key: str = "",
                 banned: Iterable[str] = ()) -> None:
        self.key = key or _b64(secrets.token_bytes(16))
        self.clock = clock
        self.members: dict[str, Member] = {}
        self.jobs: dict[str, Job] = {}
        self.banned: set[str] = set(banned)
        self.closed = False
        self.cond = threading.Condition()

    # ---- 成员 ----

    def join(self, key: str, name: str, client: str, *, host: bool = False) -> Member:
        if not hmac.compare_digest(str(key).encode(), self.key.encode()):
            raise RoomError("邀请码无效或已过期，请向房主要新的")
        with self.cond:
            if client in self.banned:
                raise RoomError("房主已把你移出房间")
            name = clean_name(name)
            existing = next((m for m in self.members.values() if m.client == client), None)
            taken = {m.name for m in self.members.values() if m is not existing}
            unique, number = name, 2
            while unique in taken:
                unique, number = f"{name}{number}", number + 1
            if existing:  # 断线重连，保留原来的身份
                existing.name, existing.seen = unique, self.clock()
                return existing
            self._drop_stale()
            if len(self.members) >= MAX_MEMBERS:
                raise RoomError(f"房间满了，最多 {MAX_MEMBERS} 人")
            member = Member(
                secrets.token_hex(4), unique, _b64(secrets.token_bytes(24)), client,
                host, self.clock(),
            )
            self.members[member.id] = member
            return member

    def _drop_stale(self) -> None:
        limit = self.clock() - 3600
        for member in [m for m in self.members.values() if m.seen < limit and not m.host]:
            del self.members[member.id]

    def authenticate(self, token: str) -> Member:
        with self.cond:
            if self.closed:
                raise RoomError("房主关闭了房间")
            for member in self.members.values():
                if hmac.compare_digest(member.token.encode(), str(token).encode()):
                    return member
        raise RoomError("不在房间里，请重新加入")

    def close(self) -> None:
        """已经连着的人也立刻失效，不只是不再接新连接。"""
        with self.cond:
            self.closed = True
            self.cond.notify_all()

    def online(self, member: Member) -> bool:
        return self.clock() - member.seen < OFFLINE_AFTER

    def leave(self, member: Member) -> None:
        with self.cond:
            self.members.pop(member.id, None)
            self._sweep()
            self.cond.notify_all()

    def kick(self, by: Member, member_id: str) -> None:
        if not by.host:
            raise RoomError("只有开房间的电脑可以移出其他电脑")
        with self.cond:
            member = self.members.get(member_id)
            if member is None or member.host:
                raise RoomError("没有这台电脑")
            self.banned.add(member.client)
        self.leave(member)

    def sync(self, member: Member, agents: Any, tasks: Any) -> dict[str, Any]:
        """心跳：上报自己的 agent 和任务进度，取回整个房间的情况。"""
        with self.cond:
            member.seen = self.clock()
            member.agents = _clean_agents(agents)
            member.tasks = _clean_tasks(tasks)
            self._sweep()
        return self.overview(member)

    def overview(self, member: Member) -> dict[str, Any]:
        with self.cond:
            return {
                "you": member.id,
                "members": [
                    {
                        "id": m.id, "name": m.name, "host": m.host, "online": self.online(m),
                        "agents": m.agents if self.online(m) else [],
                        "tasks": m.tasks,
                    }
                    for m in self.members.values()
                ],
            }

    # ---- 请求转发 ----

    def ask(self, sender: Member, body: dict[str, Any]) -> str:
        with self.cond:
            self._sweep()
            target = self.members.get(str(body.get("to")))
            if target is None or not self.online(target):
                raise RoomError("那台电脑不在线")
            agent = str(body.get("agent"))
            kind = str(body.get("kind") or "ask")
            shared = next((a for a in target.agents if a["alias"] == agent), None)
            if shared is None:
                raise RoomError(f"{target.name} 没有共享 {agent}")
            if kind not in shared["kinds"]:
                raise RoomError(f"{target.name} 的 {agent} 不接受这类请求")
            # 编号由请求方给：断线重发时不会让对方多跑一次
            job_id = str(body.get("id", ""))
            if not re.fullmatch(r"[0-9a-f]{16}", job_id):
                raise RoomError("请求编号不对")
            if job_id in self.jobs:
                if self.jobs[job_id].sender != sender.id:
                    raise RoomError("请求编号不对")
                return job_id
            waiting = [j for j in self.jobs.values()
                       if j.sender == sender.id and j.state not in ("done", "error")]
            if len(waiting) >= MAX_PENDING:
                raise RoomError("同时在等的请求太多")
            now = self.clock()
            job = Job(
                job_id, sender.id, target.id, agent,
                str(body.get("role", ""))[:40], str(body.get("title", ""))[:100],
                str(body.get("system", "")), str(body.get("user", "")), kind,
                created=now, changed=now, asked=now,
            )
            self.jobs[job.id] = job
            self.cond.notify_all()
            return job.id

    def poll(self, member: Member, free: list[str], wait: float) -> dict[str, Any] | None:
        """取一个发给自己的请求；没有就等一会儿。"""
        deadline = time.monotonic() + wait
        with self.cond:
            while True:
                member.seen = self.clock()
                self._sweep()
                for job in self.jobs.values():
                    if job.target == member.id and job.state == "queued" and job.agent in free:
                        self._move(job, "offered")
                        sender = self.members.get(job.sender)
                        return {
                            "id": job.id, "agent": job.agent, "role": job.role, "kind": job.kind,
                            "title": job.title, "system": job.system, "user": job.user,
                            "from": job.sender, "from_name": sender.name if sender else "",
                        }
                left = deadline - time.monotonic()
                if left <= 0:
                    return None
                self.cond.wait(min(left, 5.0))

    def update(self, member: Member, job_id: str, state: str, text: str) -> bool:
        """执行方回报；返回 False 表示这个请求已经不需要了。"""
        with self.cond:
            job = self.jobs.get(job_id)
            if job is None or job.target != member.id:
                return False
            if job.state not in ("offered", "waiting", "running"):
                return False
            if state not in ("waiting", "running", "done", "error"):
                raise RoomError("状态不对")
            if state != job.state:  # 重复回报同一状态只是问一声还要不要，不刷新计时
                job.text = text
                self._move(job, state)
            return True

    def wait_for(self, member: Member, job_id: str, wait: float) -> dict[str, Any]:
        deadline = time.monotonic() + wait
        with self.cond:
            job = self.jobs.get(job_id)
            if job is None or job.sender != member.id:
                raise RoomError("请求不存在或已经过期")
            first = job.state
            while True:
                member.seen = job.asked = self.clock()
                self._sweep()
                left = deadline - time.monotonic()
                if job.state in ("done", "error") or job.state != first or left <= 0:
                    break
                self.cond.wait(min(left, 5.0))
            return {"state": job.state, "text": job.text}

    def put_file(self, member: Member, job_id: str, name: str, offset: int, data: bytes) -> bool:
        """执行方分块传回文件；返回 False 表示这个请求已经不需要了。"""
        with self.cond:
            job = self.jobs.get(job_id)
            if job is None or job.target != member.id or job.state != "running":
                return False
            if job.kind not in ("image", "audio") or not re.fullmatch(r"[\w-]{1,40}\.\w{1,5}", name):
                raise RoomError("不能传这个文件")
            stored = job.files.setdefault(name, bytearray())
            if not 0 <= offset <= len(stored) or len(job.files) > 8:
                raise RoomError("文件分块对不上")
            total = sum(len(f) for j in self.jobs.values() for f in j.files.values())
            if total + len(data) > MAX_FILES:
                raise RoomError("房间暂存的文件太多，请稍后再试")
            stored[offset:] = data  # 重发同一块会覆盖，不会重复追加
            return True

    def get_file(self, member: Member, job_id: str, name: str, offset: int) -> tuple[bytes, int]:
        with self.cond:
            job = self.jobs.get(job_id)
            if job is None or job.sender != member.id or name not in job.files:
                raise RoomError("文件不存在或已经过期")
            job.changed = self.clock()  # 正在取，先别清掉
            data = job.files[name]
            return bytes(data[max(0, offset) : max(0, offset) + CHUNK]), len(data)

    def cancel(self, member: Member, job_id: str) -> None:
        """取消，或者结果已经取走、可以清掉了。"""
        with self.cond:
            job = self.jobs.get(job_id)
            if job is not None and job.sender == member.id:
                del self.jobs[job_id]
                self.cond.notify_all()

    def _move(self, job: Job, state: str) -> None:
        job.state, job.changed = state, self.clock()
        if state not in ("queued", "offered"):  # 对方已经收到，不用再留着材料
            job.system = job.user = ""
        self.cond.notify_all()

    def _sweep(self) -> None:
        """对方掉线、超时的请求要给出结果，不能让请求方一直等。"""
        now = self.clock()
        for job in list(self.jobs.values()):
            age = now - job.changed
            target = self.members.get(job.target)
            if job.state in ("done", "error"):
                if age > KEEP_FINISHED:
                    del self.jobs[job.id]
                continue
            if job.state == "offered" and age > OFFER_TIMEOUT:
                self._move(job, "queued")
            if now - job.asked > ABANDONED_AFTER:
                del self.jobs[job.id]  # 执行方下次回报时会得知不用跑了
                continue
            problem = ""
            if target is None or not self.online(target):
                problem = "那台电脑掉线了"
            elif job.state in ("queued", "offered") and not any(
                a["alias"] == job.agent for a in target.agents
            ):
                problem = "那台电脑停止共享这个模型了"
            elif job.state == "running" and age > RUN_TIMEOUT[job.kind]:
                problem = "那台电脑太久没有返回结果"
            elif job.state in ("queued", "waiting") and now - job.created > PICKUP_TIMEOUT:
                problem = "那台电脑一直没有批准"
            if problem:
                job.text = problem
                self._move(job, "error")


def _clean_agents(value: Any) -> list[dict[str, Any]]:
    result = []
    for item in value[:24] if isinstance(value, list) else []:
        if isinstance(item, dict) and re.fullmatch(ALIAS, str(item.get("alias"))):
            kinds = item.get("kinds")
            result.append(
                {
                    "alias": item["alias"],
                    "family": str(item.get("family", ""))[:20],
                    "kinds": [k for k in KINDS if k in kinds] if isinstance(kinds, list) else ["ask"],
                    "repo": str(item.get("repo", ""))[:80],
                    "note": clean_text(item.get("note", ""), 120),
                    "busy": bool(item.get("busy")),
                    "done": item["done"] if isinstance(item.get("done"), int) else 0,
                }
            )
    return result


def _clean_tasks(value: Any) -> list[dict[str, Any]]:
    """进度来自其他人的电脑，限制大小，避免撑爆房间。"""

    def items(data: Any, key: str, limit: int) -> list[dict[str, Any]]:
        found = data.get(key) if isinstance(data, dict) else None
        return [x for x in found[-limit:] if isinstance(x, dict)] if isinstance(found, list) else []

    def number(data: dict[str, Any], key: str) -> float:
        found = data.get(key)
        return found if isinstance(found, (int, float)) and abs(found) < 1e12 else 0

    return [
        {
            "kind": str(task.get("kind", ""))[:20], "title": str(task.get("title", ""))[:80],
            "status": str(task.get("status", ""))[:20], "elapsed": number(task, "elapsed"),
            "stages": [
                {
                    "name": str(stage.get("name", ""))[:40],
                    "steps": [
                        {
                            "name": str(step.get("name", ""))[:40],
                            "agent": str(step.get("agent", ""))[:40],
                            "state": str(step.get("state", ""))[:20],
                            "seconds": number(step, "seconds"),
                        }
                        for step in items(stage, "steps", 20)
                    ],
                }
                for stage in items(task, "stages", 30)
            ],
        }
        for task in items({"tasks": value}, "tasks", 5)
    ]


# ---------------------------------------------------------------- 服务端


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"  # Windows 上这个选项会让两个程序抢同一端口
    request_queue_size = 32

    def __init__(self, port: int, handler: type, context: ssl.SSLContext) -> None:
        self.context = context
        # 尽量同时收 IPv6 和 IPv4
        self.address_family = socket.AF_INET6 if socket.has_dualstack_ipv6() else socket.AF_INET
        super().__init__(("::" if self.address_family == socket.AF_INET6 else "0.0.0.0", port), handler)

    def server_bind(self) -> None:
        if self.address_family == socket.AF_INET6:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        socketserver.TCPServer.server_bind(self)  # 跳过 HTTPServer 的域名反查，有的网络要等好几秒
        self.server_name, self.server_port = "", self.server_address[1]

    def finish_request(self, request: Any, client_address: Any) -> None:
        # 握手放在各自的线程里，一个不说话的连接不会卡住别人
        request.settimeout(40)
        with self.context.wrap_socket(request, server_side=True) as secure:
            super().finish_request(secure, client_address)

    def handle_error(self, request: Any, client_address: Any) -> None:
        pass  # 端口扫描、断线都会走到这里，不刷屏


class RoomServer:
    def __init__(
        self,
        port: int = DEFAULT_PORT,
        room: Room | None = None,
        certificate: tuple[bytes, str] | None = None,
    ) -> None:
        self.room = room or Room()
        self.certificate = certificate or make_certificate()  # 重开时用原来的，邀请码才不变
        pem, self.fingerprint = self.certificate
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        # ssl 只能从文件读证书，读完立刻删掉
        handle, path = tempfile.mkstemp(prefix="aidiscuss_")
        try:
            with os.fdopen(handle, "wb") as file:
                file.write(pem)
            context.load_cert_chain(path)
        finally:
            os.unlink(path)
        room_ref = self.room
        failures: dict[str, list[float]] = {}
        guard = threading.Lock()

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:
                pass

            def _too_many_failures(self, failed: bool = False) -> bool:
                """同一地址一分钟内试错太多次就先不理它。"""
                now = time.monotonic()
                with guard:
                    if len(failures) > 1000:
                        failures.clear()
                    recent = [t for t in failures.get(self.client_address[0], []) if now - t < 60]
                    if failed:
                        recent.append(now)
                    failures[self.client_address[0]] = recent
                    return len(recent) >= 20

            def do_POST(self) -> None:  # noqa: N802
                try:
                    size = int(self.headers.get("Content-Length") or 0)
                    if not 0 <= size <= MAX_BODY:
                        self.close_connection = True
                        return self._reply(413, {"error": "内容太大"})
                    body = json.loads(self.rfile.read(size) or b"{}")
                    if not isinstance(body, dict):
                        raise ValueError
                    if self.path == "/join" and self._too_many_failures():
                        return self._reply(429, {"error": "尝试次数太多，请一分钟后再试"})
                    self._reply(200, self._route(self.path, body))
                except RoomError as exc:
                    if self.path == "/join":
                        self._too_many_failures(failed=True)
                    self._reply(400, {"error": str(exc)})
                except (ValueError, TypeError, KeyError):
                    self._reply(400, {"error": "请求格式不对"})

            def _route(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
                if path == "/join":
                    if body.get("version") != PROTOCOL:
                        raise RoomError("双方版本不同，请都更新到同一版本")
                    member = room_ref.join(
                        body.get("key", ""), body.get("name", ""), str(body.get("client", ""))[:64]
                    )
                    return {"id": member.id, "token": member.token, "name": member.name}
                token = (self.headers.get("Authorization") or "").removeprefix("Bearer ")
                me = room_ref.authenticate(token)
                wait = min(max(float(body.get("wait") or 0), 0.0), 25.0)
                if path == "/sync":
                    return room_ref.sync(me, body.get("agents"), body.get("tasks"))
                if path == "/members":
                    return room_ref.overview(me)
                if path == "/poll":
                    return {"job": room_ref.poll(me, list(body.get("free") or []), wait)}
                if path == "/update":
                    return {"wanted": room_ref.update(
                        me, str(body["job"]), str(body["state"]), str(body.get("text") or ""))}
                if path == "/ask":
                    return {"job": room_ref.ask(me, body)}
                if path == "/wait":
                    return room_ref.wait_for(me, str(body["job"]), wait)
                if path == "/put":
                    data = base64.b64decode(str(body["data"]), validate=True)
                    return {"wanted": room_ref.put_file(
                        me, str(body["job"]), str(body["name"]), int(body["offset"]), data)}
                if path == "/get":
                    data, total = room_ref.get_file(
                        me, str(body["job"]), str(body["name"]), int(body["offset"]))
                    return {"data": base64.b64encode(data).decode(), "total": total}
                if path == "/cancel":
                    room_ref.cancel(me, str(body["job"]))
                    return {}
                if path == "/leave":
                    room_ref.leave(me)
                    return {}
                if path == "/kick":
                    room_ref.kick(me, str(body["member"]))
                    return {}
                raise RoomError("没有这个接口，双方版本可能不同")

            def _reply(self, code: int, data: dict[str, Any]) -> None:
                raw = json.dumps(data, ensure_ascii=False).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        try:
            self.server = _Server(port, Handler, context)
        except OSError as exc:
            raise RoomError(f"端口 {port} 用不了，可能被占用，请换一个端口：{exc}") from exc
        self.port: int = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def invite(self, hosts: list[str] | None = None) -> Invite:
        return Invite(
            tuple(hosts if hosts is not None else local_addresses()),
            self.port, self.room.key, self.fingerprint,
        )

    def close(self) -> None:
        self.room.close()
        self.server.shutdown()
        self.server.server_close()


# ---------------------------------------------------------------- 客户端


class RoomClient:
    """连接房间。每个线程各用一条连接，断了自动重连一次。"""

    def __init__(self, host: str, port: int, fingerprint: str, token: str = "", me: str = "",
                 name: str = "") -> None:
        self.host, self.port, self.fingerprint = host, port, fingerprint
        self.token, self.me, self.name = token, me, name
        self._local = threading.local()

    @staticmethod
    def join(invite: Invite, name: str, client: str, host: str = "") -> "RoomClient":
        """依次尝试邀请码里的地址；host 可以手动指定对方 IP。"""
        hosts = [host.strip().strip("[]")] if host.strip() else list(invite.hosts)
        if not hosts:
            raise RoomError("邀请码里没有地址，请填写开房间那台的 IP")
        problems: list[str] = []

        def attempt(address: str) -> RoomClient:
            candidate = RoomClient(address, invite.port, invite.fingerprint)
            data = candidate.call(
                "/join",
                {"version": PROTOCOL, "key": invite.key, "name": name, "client": client},
                timeout=6,
            )
            return RoomClient(address, invite.port, invite.fingerprint,
                              data["token"], data["id"], data["name"])

        # 同时试所有地址，用先通的。同一 client 重复加入算重连，不会多出成员
        pool = ThreadPoolExecutor(len(hosts))
        refused: RoomError | None = None
        try:
            futures = {pool.submit(attempt, address): address for address in hosts}
            for future in as_completed(futures):
                try:
                    return future.result()
                except RoomError as exc:  # 连到了但被拒绝；别的地址可能才是真的房主
                    refused = exc
                except OSError as exc:
                    problems.append(f"{futures[future]}：{_network_problem(exc)}")
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        if refused:
            raise refused
        raise RoomError(
            f"连不上房主（端口 {invite.port}）：\n" + "\n".join(problems)
            + "\n不在同一个局域网时，房主需要公网 IP 加端口映射，或者双方都用 Tailscale 一类的虚拟局域网。"
        )

    def _connect(self, timeout: float) -> http.client.HTTPSConnection:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE  # 不走系统信任链，下面直接比对指纹
        connection = http.client.HTTPSConnection(
            self.host, self.port, timeout=timeout, context=context
        )
        connection.connect()
        der = connection.sock.getpeercert(binary_form=True) or b""
        if not hmac.compare_digest(hashlib.sha256(der).hexdigest(), self.fingerprint):
            connection.close()
            raise RoomError("证书和邀请码不一致，可能连到了别的程序，或者房主重开了房间")
        return connection

    def call(self, path: str, body: dict[str, Any], timeout: float = 15.0) -> dict[str, Any]:
        raw = json.dumps(body, ensure_ascii=False).encode()
        if len(raw) > MAX_BODY:
            raise RoomError("材料太大，发不出去，请调小 --context-budget")
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {self.token}"}
        for attempt in range(2):
            connection = getattr(self._local, "connection", None)
            reused = connection is not None
            try:
                if connection is None:
                    connection = self._connect(timeout)
                    self._local.connection = connection
                connection.sock.settimeout(timeout)
                connection.request("POST", path, raw, headers)
                response = connection.getresponse()
                data = json.loads(response.read())
            except (OSError, http.client.HTTPException, AttributeError, ValueError) as exc:
                self._local.connection = None
                if connection is not None:
                    connection.close()
                # 空闲连接被对方关掉很常见，换条新的再试；新连接也失败才是真的不通
                if reused and attempt == 0:
                    continue
                raise exc if isinstance(exc, OSError) else OSError(str(exc)) from exc
            if response.status != 200:
                raise RoomError(str(data.get("error") or f"房间返回 {response.status}"))
            return data
        raise OSError("连接失败")

    # ---- 传文件 ----

    def upload(self, job: str, path: Path) -> bool:
        """传一个文件；返回 False 表示对方不要了。"""
        data, offset = path.read_bytes(), 0
        while True:
            part = data[offset : offset + CHUNK]
            body = {"job": job, "name": path.name, "offset": offset,
                    "data": base64.b64encode(part).decode()}
            if not self.call("/put", body, 60)["wanted"]:
                return False
            offset += len(part)
            if offset >= len(data):
                return True

    def download(self, job: str, name: str, limit: int) -> bytes:
        data = bytearray()
        while True:
            reply = self.call("/get", {"job": job, "name": name, "offset": len(data)}, 60)
            if reply["total"] > limit:
                raise RoomError("传来的文件太大")
            part = base64.b64decode(reply["data"])
            data += part
            if len(data) >= reply["total"] or not part:
                return bytes(data)

    # ---- 供下次启动或别的进程使用 ----

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {"host": self.host, "port": self.port, "fingerprint": self.fingerprint,
                "token": self.token, "me": self.me, "name": self.name}
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            json.dump(data, file)

    @staticmethod
    def load(path: Path) -> "RoomClient | None":
        try:
            return RoomClient(**json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError):
            return None


def _network_problem(exc: OSError) -> str:
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "没有回应"
    if isinstance(exc, ConnectionRefusedError):
        return "那台电脑没有开房间，或被防火墙拦下"
    return str(exc)[:80]


# ---------------------------------------------------------------- 发送前检查

_SECRET_PATTERNS = [
    ("私钥", r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    ("API 密钥", r"\bsk-[A-Za-z0-9_-]{24,}"),
    ("GitHub 令牌", r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})"),
    ("AWS 密钥", r"\bAKIA[0-9A-Z]{16}\b"),
    ("Google 密钥", r"\bAIza[0-9A-Za-z_-]{35}\b"),
]


def find_secrets(text: str) -> list[str]:
    """发给别人之前查一遍明显的密钥。只能拦常见格式，不能代替人检查。"""
    return [label for label, pattern in _SECRET_PATTERNS if re.search(pattern, text)]
