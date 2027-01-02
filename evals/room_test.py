r"""联机测试：真实的本机 HTTPS 房间 + 假模型，不消耗额度。

用法：
    .venv\Scripts\python.exe evals\room_test.py [名字里的关键词 ...]
"""
from __future__ import annotations

import asyncio
import faulthandler
import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import node as node_mod  # noqa: E402
from app import progress, remote  # noqa: E402
from app import room as room_mod  # noqa: E402
from app.config import ModelSpec  # noqa: E402
from app.gui import Gui  # noqa: E402
from app.llm import LLMError  # noqa: E402
from app.node import Node, check_isolated  # noqa: E402
from app.room import Invite, Room, RoomClient, RoomError, RoomServer, find_secrets  # noqa: E402

node_mod.SYNC_EVERY = 0.2
node_mod.CONFIRM_EVERY = 0.2


def spec(alias: str) -> ModelSpec:
    return ModelSpec(alias=alias, family="f-" + alias, transport="cli",
                     cli_command=(sys.executable,), cli_isolated_command=(sys.executable,))


async def echo(model, system, user, **_):  # noqa: ANN001, ANN003, ANN201
    assert _.get("isolated"), "替别人跑必须用隔离调用"
    return "回答：" + user


def wait(check, seconds: float = 12.0):  # noqa: ANN001, ANN201
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        value = check()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("等不到预期状态")


def raises(kind, func, text: str = "") -> None:  # noqa: ANN001
    try:
        func()
    except kind as exc:
        assert text in str(exc), f"{exc!r} 里没有 {text!r}"
        return
    raise AssertionError(f"应当报错：{text}")


class Party:
    """一个房主加几个客人。每个 Node 当成一台电脑。"""

    def __init__(self, *guests: str, run=echo, own: bool = True) -> None:  # noqa: ANN001
        self.nodes: dict[str, Node] = {}
        for name in ("甲", *guests):
            home = Path(tempfile.mkdtemp(dir=os.environ["AIDISCUSS_RUNTIME"]))
            item = Node({a: spec(a) for a in ("codex", "deepseek")}, run, home)
            item.share_progress = False
            self.nodes[name] = item
        self.nodes["甲"].host("甲", 0)
        self.code = self.nodes["甲"].invite()
        for name in guests:
            self.nodes[name].join(self.code, name, "127.0.0.1")
        if own:
            for item in self.nodes.values():
                item.change_settings({"own_devices": True})

    def __getitem__(self, name: str) -> Node:
        return self.nodes[name]

    def share(self, name: str, alias: str = "codex") -> None:
        self[name].set_shared(alias, True)
        wait(lambda: self[name].shared[alias].state == "on")
        # 等所有人都看到
        for item in self.nodes.values():
            wait(lambda i=item: any(
                m["name"] == name and any(a["alias"] == alias for a in m["agents"])
                for m in i.members))

    def ask(self, sender: str, target: str, text: str = "问题", alias: str = "codex",
            kind: str = "ask") -> dict:
        """像 ask_remote 一样发请求并等结果。"""
        client = self[sender].client
        assert client
        member = next(m["id"] for m in self[sender].members if m["name"] == target)
        job = os.urandom(8).hex()
        client.call("/ask", {"id": job, "to": member, "agent": alias, "kind": kind, "role": "skeptic",
                             "title": "测试", "system": "系统", "user": text})
        while True:
            reply = client.call("/wait", {"job": job, "wait": 5}, 20)
            if reply["state"] in ("done", "error"):
                return reply

    def background(self, *args, **kwargs):  # noqa: ANN002, ANN003, ANN201
        box: dict = {}

        def work() -> None:
            try:
                box.update(self.ask(*args, **kwargs))
            except (RoomError, OSError) as exc:
                box.update(state="exception", text=str(exc))

        threading.Thread(target=work, daemon=True).start()
        return box

    def pending(self, name: str):  # noqa: ANN201
        return wait(lambda: next((j for j in self[name].incoming if j.state == "waiting"), None))

    def close(self) -> None:
        for item in reversed(self.nodes.values()):
            item.leave()


def party(*guests: str, **kwargs):  # noqa: ANN003, ANN201
    from contextlib import closing

    return closing(Party(*guests, **kwargs))


# ---------------------------------------------------------------- 邀请码与连接


def test_invite(base: Path) -> None:
    code = Invite(("1.2.3.4", "::1"), 8765, "k" * 22, "ab" * 32).encode()
    back = Invite.decode(code[:30] + "\n " + code[30:])  # 聊天软件折行
    assert back.hosts == ("1.2.3.4", "::1") and back.port == 8765 and back.fingerprint == "ab" * 32
    for bad in ("", "AID-", code[:-9], "hello", "AID-AAAA"):
        raises(RoomError, lambda b=bad: Invite.decode(b), "邀请码")


def test_wrong_key_and_certificate(base: Path) -> None:
    server, other = RoomServer(0), RoomServer(0)
    try:
        good = server.invite(["127.0.0.1"])
        wrong = Invite(good.hosts, good.port, "x" * 22, good.fingerprint)
        raises(RoomError, lambda: RoomClient.join(wrong, "乙", "c1"), "邀请码无效")
        swapped = Invite(good.hosts, other.port, good.key, good.fingerprint)
        raises(RoomError, lambda: RoomClient.join(swapped, "乙", "c1"), "证书")
        raises(RoomError, lambda: RoomClient("127.0.0.1", good.port, good.fingerprint, "fake")
               .call("/sync", {}), "重新加入")
        for _ in range(25):  # 连续试错会被挡住
            try:
                RoomClient.join(wrong, "乙", "c1")
            except RoomError as exc:
                message = str(exc)
        assert "次数太多" in message
    finally:
        server.close()
        other.close()


def test_picks_reachable_address(base: Path) -> None:
    server = RoomServer(0)
    try:
        started = time.monotonic()
        client = RoomClient.join(server.invite(["192.0.2.1", "127.0.0.1"]), "乙", "c1")
        assert client.host == "127.0.0.1" and time.monotonic() - started < 4
        assert len(server.room.members) == 1
    finally:
        server.close()


def test_unreachable_message(base: Path) -> None:
    invite = Invite(("127.0.0.1",), 1, "k" * 22, "ab" * 32)
    raises(RoomError, lambda: RoomClient.join(invite, "乙", "c1"), "连不上房主")


def test_reconnect_keeps_identity(base: Path) -> None:
    room = Room()
    first = room.join(room.key, "乙", "c1")
    assert room.join(room.key, "乙", "c1") is first
    assert room.join(room.key, "乙", "c2").name == "乙2"
    assert room.join(room.key, "a/b\n=c", "c3").name == "a b c"  # 名字会用在 名字/模型 里


# ---------------------------------------------------------------- 在线情况与请求


def test_presence_and_answer(base: Path) -> None:
    with party("乙", "丙") as p:
        p.share("乙")
        p.share("乙", "deepseek")
        seen = {m["name"]: len(m["agents"]) for m in p["丙"].members}
        assert seen == {"甲": 0, "乙": 2, "丙": 0}, seen
        # 客人之间不直连，经房主转发
        box = p.background("丙", "乙", "长" * 200_000)
        job = p.pending("乙")
        assert job.sender_name == "丙" and p["乙"].state()["incoming"][0]["from"] == "丙"
        time.sleep(0.5)
        assert not box, "没同意之前不能跑"
        p["乙"].decide(job.id, "once")
        wait(lambda: box)
        assert box == {"state": "done", "text": "回答：" + "长" * 200_000}
        # 只同意一次的，下次还要问；选了以后都同意就不再问
        box = p.background("丙", "乙")
        p["乙"].decide(p.pending("乙").id, "always")
        wait(lambda: box)
        assert p.ask("丙", "乙")["state"] == "done"
        assert p["乙"].shared["codex"].done == 3 and p["乙"].used == 3


def test_auto_accept(base: Path) -> None:
    with party("乙", "丙") as p:
        p.share("乙")
        first = p.background("甲", "乙")
        p.pending("乙")
        p["乙"].change_settings({"accept_ask": True})  # 已经在等的也一起放行
        wait(lambda: first)
        assert first["state"] == "done"
        assert p.ask("丙", "乙")["state"] == "done"
        p["乙"].limit = 2  # 次数上限照样有效
        wait(lambda: not next(m for m in p["甲"].members if m["name"] == "乙")["agents"])
        raises(RoomError, lambda: p.ask("甲", "乙"), "没有共享")
        p["乙"].limit = 20
        p["乙"].change_settings({"accept_ask": False})
        wait(lambda: next(m for m in p["甲"].members if m["name"] == "乙")["agents"])
        box = p.background("甲", "乙")
        p["乙"].decide(p.pending("乙").id, "refuse")  # 关掉后又要逐个问
        wait(lambda: box)
        # 替别人写代码是另一个开关
        p["乙"].change_settings({"accept_ask": True})
        box = p.background("甲", "乙", kind="code")
        p["乙"].decide(p.pending("乙").id, "refuse")
        wait(lambda: box)
        p["乙"].quit_room()  # 换一批人之前自动关掉
        assert not p["乙"].state()["settings"]["accept_ask"]


def test_refuse(base: Path) -> None:
    with party("乙") as p:
        p.share("乙")
        box = p.background("甲", "乙")
        p["乙"].decide(p.pending("乙").id, "refuse")
        wait(lambda: box)
        assert box["state"] == "error" and "拒绝" in box["text"]
        wait(lambda: p["乙"].used == 0)  # 没跑就不占次数
        assert not p["乙"].shared["codex"].busy


def test_not_shared(base: Path) -> None:
    with party("乙") as p:
        wait(lambda: len(p["甲"].members) == 2)
        raises(RoomError, lambda: p.ask("甲", "乙"), "没有共享")


def test_unshare_fails_queued(base: Path) -> None:
    gate = threading.Event()

    async def slow(model, system, user, **_):  # noqa: ANN001, ANN003, ANN202
        if "NO ACCESS" not in user:
            await asyncio.to_thread(gate.wait, 10)
        return "好"

    with party("乙", run=slow) as p:
        p.share("乙")
        first = p.background("甲", "乙")
        p["乙"].decide(p.pending("乙").id, "always")
        second = p.background("甲", "乙")
        time.sleep(0.5)
        p["乙"].set_shared("codex", False)
        wait(lambda: second)
        assert "停止共享" in second["text"]
        gate.set()
        wait(lambda: first)
        assert first["state"] == "done", "已经在跑的应当跑完"


def _sleeping(started: list):  # noqa: ANN202
    async def run(model, system, user, on_start=None, **_):  # noqa: ANN001, ANN003, ANN202
        if "NO ACCESS" in user:
            return "NO ACCESS"
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        started.append(proc)
        on_start(proc)
        await asyncio.to_thread(proc.wait)
        raise LLMError("进程被停了")

    return run


def test_cancel_kills_process(base: Path) -> None:
    started: list = []
    with party("乙", run=_sleeping(started)) as p:
        p.share("乙")
        me = p["甲"].client
        target = next(m["id"] for m in p["甲"].members if m["name"] == "乙")
        me.call("/ask", {"id": "a" * 16, "to": target, "agent": "codex", "user": "x"})
        p["乙"].decide(p.pending("乙").id, "once")
        wait(lambda: started)
        me.call("/cancel", {"job": "a" * 16})
        assert started[0].wait(8) != 0
        wait(lambda: p["乙"].incoming[0].state == "cancelled" and not p["乙"].shared["codex"].busy)


def test_leaving_kills_and_reports(base: Path) -> None:
    started: list = []
    with party("乙", run=_sleeping(started)) as p:
        p.share("乙")
        box = p.background("甲", "乙")
        p["乙"].decide(p.pending("乙").id, "once")
        wait(lambda: started)
        p["乙"].leave()
        assert started[0].wait(8) != 0
        wait(lambda: box)
        assert box["state"] == "error"


def test_failure_hides_local_detail(base: Path) -> None:
    async def broken(model, system, user, **_):  # noqa: ANN001, ANN003, ANN202
        if "NO ACCESS" in user:
            return "NO ACCESS"
        raise LLMError(r"C:\Users\someone\secret 出错")

    with party("乙", run=broken) as p:
        p.share("乙")
        box = p.background("甲", "乙")
        p["乙"].decide(p.pending("乙").id, "once")
        wait(lambda: box)
        assert box["state"] == "error" and "someone" not in box["text"]
        assert "someone" in p["乙"].incoming[0].detail  # 自己能看到原因


def test_limit(base: Path) -> None:
    with party("乙") as p:
        p["乙"].limit = 1
        p.share("乙")
        box = p.background("甲", "乙")
        p["乙"].decide(p.pending("乙").id, "always")
        wait(lambda: box)
        wait(lambda: not next(m for m in p["甲"].members if m["name"] == "乙")["agents"])
        raises(RoomError, lambda: p.ask("甲", "乙"), "没有共享")


def test_leaving_stops_rejoin(base: Path) -> None:
    """房主不在时后台会一直重连；人点了离开，就不能再被拉回去。"""
    with party("乙") as p:
        p["乙"].change_settings({"rejoin": True})
        p["甲"].shutdown()
        wait(lambda: p["乙"].rejoining)
        p["乙"].quit_room()
        wait(lambda: not p["乙"].rejoining, 5)
        assert p["乙"].client is None and not p["乙"]._last_file().exists()

    # 离开的那一刻刚好连上了
    with party("乙") as p:
        me = p["乙"]
        me.change_settings({"rejoin": True})
        join, code = me.join, p.code
        me.leave()

        def slow(*args) -> None:  # noqa: ANN002
            me.quit_room()
            join(*args)

        me.join = slow
        me._remember({"mode": "guest", "name": "乙", "code": code, "address": ""})
        me._rejoin_loop()
        assert me.client is None and not me._last_file().exists()


def test_rejoin_after_restart(base: Path) -> None:
    """两边都重启：邀请码不变，自动回来，恢复共享和自动同意。"""
    p = Party("乙")
    try:
        for item in p.nodes.values():
            item.change_settings({"rejoin": True})
        p.share("乙")
        p["乙"].change_settings({"accept_ask": True})
        port, homes = p["甲"].server.port, {n: i.home for n, i in p.nodes.items()}
        for item in p.nodes.values():
            item.shutdown()
        wait(lambda: not p["乙"].rejoining)
        for name, home in homes.items():
            p.nodes[name] = Node({a: spec(a) for a in ("codex", "deepseek")}, echo, home)
            p[name].resume()
        wait(lambda: p["甲"].client and p["乙"].client, 20)
        assert p["甲"].server.port == port and p["甲"].invite() == p.code
        wait(lambda: any(m["agents"] for m in p["甲"].members), 15)
        assert p.ask("甲", "乙")["state"] == "done"
    finally:
        for item in p.nodes.values():
            item.change_settings({"rejoin": False})
        p.close()


def test_new_room_resets_accept(base: Path) -> None:
    with party() as p:
        p["甲"].change_settings({"accept_task": True, "approve": True})
        p["甲"].quit_room()
        p["甲"].change_settings({"accept_task": True})
        p["甲"].host("甲", 0)
        now = p["甲"].state()["settings"]
        assert not now["accept_task"] and now["approve"]


def test_accounts_are_not_lent(base: Path) -> None:
    """用账号的模型默认不能共享；确认全是自己的电脑才行，换房间或取消确认就收回。"""
    p = Party("乙", own=False)
    try:
        node = p["乙"]
        raises(RoomError, lambda: node.set_shared("codex", True), "自己的电脑")
        assert node.shared["codex"].state == "off"
        local = ModelSpec(alias="local", family="qwen", transport="api", base_url="http://127.0.0.1:1/v1", model="m")
        node.shared["local"] = node.shared["codex"].__class__(("ask",), "qwen", spec=local)
        node.set_shared("local", True)  # 本地模型不受限制
        wait(lambda: node.shared["local"].state == "on")

        node.change_settings({"own_devices": True})
        p.share("乙")
        box = p.background("甲", "乙")
        p.pending("乙")
        node.change_settings({"own_devices": False})  # 收回，正在等的也停掉
        wait(lambda: box)
        assert box["state"] == "error" and node.shared["codex"].state == "off"
        assert node.shared["local"].state == "on"

        node.change_settings({"own_devices": True})
        p.share("乙")
        node.quit_room()
        assert not node.state()["settings"]["own_devices"] and node.shared["codex"].state == "off"
    finally:
        p.close()


def test_account_workspace_asks_every_time(base: Path) -> None:
    """用账号写代码的工位：没确认是自己的电脑时，自动同意和"这类都同意"都不生效。"""
    p = Party("乙", own=False)
    try:
        node = p["乙"]
        node.shared["codex"].kinds = ("task", "ask")
        node.shared["codex"].workspace = object()  # 只看准入，不真的干活
        node.shared["codex"].state = "on"
        wait(lambda: any(m["name"] == "乙" and m["agents"] for m in p["甲"].members))
        node.change_settings({"accept_ask": True})
        first = p.background("甲", "乙")
        job = p.pending("乙")
        time.sleep(0.3)
        assert not job.decided.is_set(), "不能自动放行"
        node.change_settings({"accept_ask": True})
        assert not job.decided.is_set(), "重新打开开关也不能放行"
        node.decide(job.id, "always")
        wait(lambda: first)
        assert not node.trusted
        second = p.background("甲", "乙")
        node.decide(p.pending("乙").id, "refuse")
        wait(lambda: second)
    finally:
        p.close()


def test_file_transfer(base: Path) -> None:
    room = Room()
    a, b = room.join(room.key, "甲", "a"), room.join(room.key, "乙", "b")
    room.sync(b, [{"alias": "sd", "kinds": ["image", "bad"]}], [])
    raises(RoomError, lambda: room.ask(a, {"id": "1" * 16, "to": b.id, "agent": "sd"}), "不接受")
    room.ask(a, {"id": "1" * 16, "to": b.id, "agent": "sd", "kind": "image", "user": "{}"})
    room.poll(b, ["sd"], 0)
    room.update(b, "1" * 16, "running", "")
    data = os.urandom(room_mod.CHUNK + 500)
    assert room.put_file(b, "1" * 16, "raw-1.png", 0, data[: room_mod.CHUNK])
    for _ in range(2):  # 重发同一块
        assert room.put_file(b, "1" * 16, "raw-1.png", room_mod.CHUNK, data[room_mod.CHUNK :])
    first, total = room.get_file(a, "1" * 16, "raw-1.png", 0)
    assert total == len(data) and first + room.get_file(a, "1" * 16, "raw-1.png", len(first))[0] == data
    raises(RoomError, lambda: room.put_file(b, "1" * 16, "../x.png", 0, b""), "不能传")
    raises(RoomError, lambda: room.put_file(b, "1" * 16, "raw-1.png", 99_999_999, b""), "对不上")
    raises(RoomError, lambda: room.get_file(b, "1" * 16, "raw-1.png", 0), "不存在")


def test_kick_and_host_leaves(base: Path) -> None:
    with party("乙", "丙") as p:
        wait(lambda: len(p["甲"].members) == 3)
        target = next(m["id"] for m in p["甲"].members if m["name"] == "乙")
        raises(RoomError, lambda: p["丙"].kick(target), "只有开房间的电脑")
        p["甲"].kick(target)
        wait(lambda: p["乙"].client is None and p["乙"].problem)
        raises(RoomError, lambda: p["乙"].join(p.code, "乙", "127.0.0.1"), "移出")
        p["甲"].leave()
        wait(lambda: p["丙"].client is None and "关闭" in p["丙"].problem)


# ---------------------------------------------------------------- 房间内部（可控时钟）


def _room():  # noqa: ANN202
    now = [0.0]
    room = Room(lambda: now[0])
    a, b = room.join(room.key, "甲", "a"), room.join(room.key, "乙", "b")
    room.sync(b, [{"alias": "codex"}], [])
    room.ask(a, {"id": "1" * 16, "to": b.id, "agent": "codex", "user": "x"})
    return room, a, b, now


def test_lost_offer_is_requeued(base: Path) -> None:
    room, a, b, now = _room()
    assert room.poll(b, ["codex"], 0)["user"] == "x"
    assert room.poll(b, ["codex"], 0) is None
    now[0] += 11  # 交出去的回包丢了，一直没确认
    assert room.poll(b, ["codex"], 0)["user"] == "x"
    assert room.update(b, "1" * 16, "waiting", "")
    now[0] += 11
    assert room.poll(b, ["codex"], 0) is None


def test_repeated_ask_and_result(base: Path) -> None:
    room, a, b, now = _room()
    room.ask(a, {"id": "1" * 16, "to": b.id, "agent": "codex", "user": "x"})  # 断线重发
    assert len(room.jobs) == 1
    raises(RoomError, lambda: room.ask(b, {"id": "1" * 16, "to": b.id, "agent": "codex"}), "编号")
    room.poll(b, ["codex"], 0)
    assert not room.update(a, "1" * 16, "done", "冒充")
    room.update(b, "1" * 16, "done", "好")
    for _ in range(2):  # 回包丢了还能再取一次
        assert room.wait_for(a, "1" * 16, 0) == {"state": "done", "text": "好"}
    raises(RoomError, lambda: room.wait_for(b, "1" * 16, 0), "不存在")


def test_unexpected_error_is_reported(base: Path) -> None:
    """对方程序里出了没料到的错也要有回话，不能让发起的人一直等。"""
    async def broken(*_, **__):  # noqa: ANN002, ANN003, ANN202
        raise RuntimeError("没料到的错")

    with party("乙") as p:
        p.share("乙")
        p["乙"].run = broken
        box = p.background("甲", "乙")
        p["乙"].decide(p.pending("乙").id, "once")
        reply = wait(lambda: box if box.get("state") else None)
        assert reply["state"] == "error" and "没能完成" in reply["text"], reply
        assert "没料到" not in reply["text"], "原始报错不发给对方"


def test_interface_addresses(base: Path) -> None:
    linux = """1: lo    inet 127.0.0.1/8 scope host lo
2: eth0    inet 192.168.1.20/24 brd 192.168.1.255 scope global eth0
2: eth0    inet6 2001:db8::5/64 scope global
3: docker0    inet 172.17.0.1/16 scope global docker0
4: tailscale0    inet 100.101.102.103/32 scope global tailscale0
5: veth12ab@if4    inet 10.9.9.9/24 scope global veth12ab"""
    assert room_mod._parse_interfaces(linux) == {"127.0.0.1", "192.168.1.20", "2001:db8::5", "100.101.102.103"}
    mac = """lo0: flags=8049<UP> mtu 16384
\tinet 127.0.0.1 netmask 0xff000000
en0: flags=8863<UP> mtu 1500
\tinet6 fe80::1c%en0 prefixlen 64 secured scopeid 0xb
\tinet 192.168.1.30 netmask 0xffffff00 broadcast 192.168.1.255
bridge100: flags=8a63<UP> mtu 1500
\tinet 192.168.64.1 netmask 0xffffff00
utun3: flags=8051<UP> mtu 1280
\tinet 100.64.1.2 --> 100.64.1.2 netmask 0xffffffff"""
    assert room_mod._parse_interfaces(mac) == {"127.0.0.1", "fe80::1c", "192.168.1.30", "100.64.1.2"}


def test_offline_and_timeouts(base: Path) -> None:
    room, a, b, now = _room()
    now[0] += 13
    assert "掉线" in room.wait_for(a, "1" * 16, 0)["text"]
    room, a, b, now = _room()
    room.poll(b, ["codex"], 0)
    room.update(b, "1" * 16, "waiting", "")
    for _ in range(int(room_mod.PICKUP_TIMEOUT / 60) + 1):  # 请求方一直在等
        now[0] += 60
        room.sync(b, [{"alias": "codex"}], [])
        room.wait_for(a, "1" * 16, 0)
    assert "没有批准" in room.wait_for(a, "1" * 16, 0)["text"]


def test_abandoned_request_stops(base: Path) -> None:
    room, a, b, now = _room()
    room.poll(b, ["codex"], 0)
    assert room.update(b, "1" * 16, "running", "")
    for _ in range(4):  # 请求方的界面还开着，但发起讨论的进程没了
        now[0] += 20
        for member in (a, b):
            room.sync(member, [{"alias": "codex"}], [])
    assert not room.update(b, "1" * 16, "running", ""), "应当让执行方停下"


def test_lost_ask_is_not_charged_twice(base: Path) -> None:
    with party("乙") as p:
        p.share("乙")
        p["乙"].change_settings({"accept_ask": True})
        real, sent = p["甲"].client, []

        class Flaky:
            def call(self, path, body, timeout=15):  # noqa: ANN001, ANN201
                reply = real.call(path, body, timeout)
                if path == "/ask":
                    sent.append(body["id"])
                    if len(sent) == 1:
                        raise OSError("回执丢了")
                return reply

        target = next(m["id"] for m in p["甲"].members if m["name"] == "乙")
        chosen = ModelSpec(alias="乙/codex", transport="remote", remote=(target, "codex"))
        assert asyncio.run(remote.ask_remote(chosen, "", "你好", client=Flaky())) == "回答：你好"
        assert len(sent) == 2 and len(set(sent)) == 1 and p["乙"].used == 1


def test_untrusted_reports_are_cleaned(base: Path) -> None:
    room, a, b, now = _room()
    task = {"title": "x" * 999, "session": r"C:\秘密", "elapsed": "坏", "stages": [
        {"name": 5, "steps": [{"name": "n", "note": "内容", "seconds": 3}, "坏"]}, None]}
    data = room.sync(b, [{"alias": "../x"}, {"alias": "ok", "done": "坏"}, 3], [task, 7])
    me = next(m for m in data["members"] if m["name"] == "乙")
    assert [x["alias"] for x in me["agents"]] == ["ok"]
    text = json.dumps(me["tasks"], ensure_ascii=False)
    assert "秘密" not in text and "内容" not in text and len(me["tasks"][0]["title"]) == 80
    room.sync(b, None, {"a": 1})


# ---------------------------------------------------------------- 共享前实测、密钥、远程调用


def test_share_refused_when_files_readable(base: Path) -> None:
    async def reads(model, system, user, **_):  # noqa: ANN001, ANN003, ANN202
        name = user.split("computer: ")[1].splitlines()[0]
        return Path(name).read_text(encoding="utf-8")

    raises(LLMError, lambda: asyncio.run(check_isolated(spec("codex"), reads)), "不能共享")
    item = Node({"codex": spec("codex")}, reads, Path(tempfile.mkdtemp(dir=base)))
    item.change_settings({"own_devices": True})
    item.set_shared("codex", True)
    wait(lambda: item.shared["codex"].error)
    assert item.shared["codex"].state == "off"


def test_only_isolatable_models_are_offered(base: Path) -> None:
    plain = ModelSpec(alias="gemini", transport="cli", cli_command=(sys.executable,))
    assert set(Node({"codex": spec("codex"), "gemini": plain}).shared) == {"codex"}


def test_secrets(base: Path) -> None:
    assert find_secrets("key = sk-" + "a" * 40) and find_secrets("ghp_" + "b" * 36)
    assert not find_secrets("sk-short, task-list, desk-" + "a" * 5)


def test_remote_models(base: Path) -> None:
    with party("乙") as p:
        p.share("乙")
        p["乙"].trusted.add((next(m["id"] for m in p["乙"].members if m["name"] == "甲"), "ask"))
        # 其他测试也在写默认位置，这里单独放
        remote.session_file = lambda: base / "room.json"
        p["甲"].client.save(remote.session_file())
        models: dict = {}
        remote.add_remote_models(models, ["deepseek", "乙/codex"])
        chosen = models["乙/codex"]
        assert chosen.family == "f-codex" and chosen.is_remote and not chosen.can_write
        remote.set_title("标题")
        assert asyncio.run(remote.ask_remote(chosen, '"role": "skeptic"', "你好")) == "回答：你好"
        assert p["乙"].incoming[0].role == "skeptic" and p["乙"].incoming[0].title == "标题"
        raises(LLMError, lambda: asyncio.run(remote.ask_remote(chosen, "", "sk-" + "a" * 40)), "没有发给")
        raises(RoomError, lambda: remote.add_remote_models({}, ["乙/deepseek"]), "乙/codex")


# ---------------------------------------------------------------- 进度与界面


def test_progress(base: Path) -> None:
    session = base / "会话"
    session.mkdir()
    item = progress.Progress(session, "discuss", "标题")
    item.stage("第 1 轮")
    step = item.begin("skeptic", "codex")
    item.end(step, note="私密内容")
    item.begin("judge", "codex")
    task = next(t for t in progress.load_tasks(50) if t["session"] == str(session.resolve()))
    assert task["status"] == "running" and "私密" not in json.dumps(node_mod._public(task), ensure_ascii=False)
    item.finish("failed", "停了")
    data = json.loads((session / "progress.json").read_text(encoding="utf-8"))
    assert [s["state"] for s in data["stages"][0]["steps"]] == ["done", "failed"]
    data.update(status="running", updated=time.time() - 60)  # 进程被强行关掉
    (session / "progress.json").write_text(json.dumps(data), encoding="utf-8")
    task = next(t for t in progress.load_tasks(50) if t["session"] == str(session.resolve()))
    assert task["status"] == "failed"


def test_gui_is_local_only(base: Path) -> None:
    gui = Gui(Node({"codex": spec("codex")}, echo))
    try:
        def request(method: str, path: str, host: str = "", token: str = "", body: str = "{}"):  # noqa: ANN202
            link = http.client.HTTPConnection("127.0.0.1", gui.port, timeout=5)
            link.request(method, path, body, {"Host": host or f"127.0.0.1:{gui.port}", "X-Token": token})
            reply = link.getresponse()
            return reply.status, reply.read().decode(), reply.headers

        code, page, headers = request("GET", "/")
        assert code == 200 and "{{nonce}}" not in page and gui.token not in page
        assert "default-src 'none'" in headers["Content-Security-Policy"]
        assert request("GET", "/", host="evil.example")[0] == 404
        assert request("POST", "/state")[0] == 403
        assert request("POST", "/state", host="evil.example", token=gui.token)[0] == 403
        code, text, _ = request("POST", "/state", token=gui.token)
        assert code == 200 and json.loads(text)["agents"][0]["alias"] == "codex"
        for path, body in (("/discuss", {"text": "x", "repo": "相对路径"}), ("/join", {"code": "坏", "name": "a"}),
                           ("/open", {"session": str(base)}), ("/host", {"name": "a", "port": 99999}),
                           ("/limit", {"limit": "abc"}), ("/settings", {"name": "approve", "on": "yes"}), ("/nothing", {})):
            code, text, _ = request("POST", path, token=gui.token, body=json.dumps(body))
            assert code == 400 and json.loads(text)["error"], path
    finally:
        gui.close()


def test_page_never_builds_html_from_data(base: Path) -> None:
    page = (ROOT / "app/web/index.html").read_text(encoding="utf-8")
    for word in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert word not in page, word


def test_cli_roles(base: Path) -> None:
    def cli(*args: str) -> tuple[int, str]:
        done = subprocess.run([sys.executable, "-m", "app.cli", *args], cwd=ROOT, encoding="utf-8",
                              capture_output=True, env={**os.environ, "AIDISCUSS_RUNTIME": str(base)})
        return done.returncode, " ".join((done.stdout + done.stderr).split())

    asked = ("discuss", "-r", "x", "--repo", str(base), "--role")
    checks = [((*asked, "nobody=codex"), "写法不对"), ((*asked, "skeptic=李四/codex"), "进房间"),
              (("execute", "-s", str(base), "--role", "coder=李四/codex"), "")]
    with ThreadPoolExecutor(3) as pool:
        for (code, text), (_, want) in zip(pool.map(lambda c: cli(*c[0]), checks), checks):
            assert code in (2, 3) and want in text, text


def main(found: dict | None = None) -> None:
    found = globals() if found is None else found
    tests = [(n, f) for n, f in found.items() if n.startswith("test_") and callable(f)]
    if sys.argv[1:]:
        tests = [(n, f) for n, f in tests if any(word in n for word in sys.argv[1:])]
    top = Path(tempfile.mkdtemp(prefix="aidiscuss_test_")).resolve()  # 有的系统临时目录有两种写法
    os.environ["AIDISCUSS_RUNTIME"] = str(top / "runtime")
    (top / "runtime").mkdir()

    def run(item):  # noqa: ANN001, ANN202
        name, func = item
        base = top / name[5:]
        base.mkdir()
        started = time.time()
        try:
            func(base)
            return name, None, time.time() - started
        except Exception:  # noqa: BLE001
            return name, traceback.format_exc(limit=-4), time.time() - started

    failed = 0
    faulthandler.dump_traceback_later(240, exit=True)  # 卡住时打印每个线程停在哪，再退出
    with ThreadPoolExecutor(max_workers=min(6, os.cpu_count() or 2)) as pool:
        for name, error, seconds in pool.map(run, tests):
            print(f"[{'FAIL' if error else 'PASS'}] {name}  {seconds:.1f}s", flush=True)
            if error:
                failed += 1
                print(error)
    shutil.rmtree(top, ignore_errors=True)
    print("\n全部通过" if not failed else f"\n{failed} 项失败")
    sys.stdout.flush()
    os._exit(1 if failed else 0)  # 后台线程不影响退出


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    main()
