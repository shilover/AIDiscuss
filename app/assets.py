"""素材任务：列清单 -> 人确认 -> 逐个生成和检查 -> 人挑选 -> 复制进项目。

生成的文件先放在会话目录里，导出之前不碰项目。
"""
from __future__ import annotations

import asyncio
import io
import json
import re
import shutil
import time
import wave
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from pydantic import BaseModel, Field
from rich.console import Console

from . import patch, progress, settings
from .config import ModelSpec
from .context import repo_tree
from .execute import ExecuteError, _read_json, _session_lock, _sha256, _write_json
from .generators import Generator, Request, generate
from .llm import LLMError, complete_json
from .prompts import SYSTEM

console = Console()

ASSETS_FILE = "assets.json"
ASSETS_MD = "assets.md"
APPROVAL_FILE = "assets_approval.json"
STATE_FILE = "assets_state.json"
FOLDER = "assets"
MAX_ITEMS = 20
MAX_TRIES = 3
MAX_PIXELS = 50_000_000


class AssetItem(BaseModel):
    id: str
    kind: str = "image"
    purpose: str = ""
    prompt: str = ""
    width: int = 1024
    height: int = 1024
    transparent: bool = False
    seconds: int = 30
    variants: int = 1
    target: str = ""


class AssetPlan(BaseModel):
    style: str = ""
    items: list[AssetItem] = Field(default_factory=list)


class AssetError(RuntimeError):
    """生成的文件不合格，可以重做。"""


# ---------------------------------------------------------------- 清单


def validate_assets(plan: AssetPlan, kinds: set[str]) -> list[str]:
    problems: list[str] = []
    if not plan.items:
        return ["没有任何素材"]
    if len(plan.items) > MAX_ITEMS:
        problems.append(f"最多 {MAX_ITEMS} 条，现在有 {len(plan.items)} 条")
    seen: set[str] = set()
    targets: set[str] = set()
    for item in plan.items:
        label = item.id or "（缺编号）"
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", item.id):
            problems.append(f"编号只能用字母数字: {item.id!r}")
        if item.id.lower() in seen:
            problems.append(f"编号重复: {item.id}")
        seen.add(item.id.lower())
        if item.kind not in kinds:
            problems.append(f"{label} 的种类 {item.kind} 没有可用的生成器")
        if not 1 <= item.variants <= 4:
            problems.append(f"{label} 的备选数量要在 1 到 4 之间")
        try:
            Request.parse(request_for(plan, item).dump())
        except LLMError as exc:
            problems.append(f"{label}：{exc}")
        item.target = re.sub(r"^(\./)+", "", item.target.strip().replace("\\", "/"))
        reason = patch.risky_path(item.target)
        suffixes = (".png", ".jpg", ".jpeg", ".webp") if item.kind == "image" else (
            ".wav", ".mp3", ".ogg", ".flac")
        if reason:
            problems.append(f"{label} 的保存位置 {item.target!r} {reason}")
        elif not item.target.lower().endswith(suffixes):
            problems.append(f"{label} 的保存位置要以 {' / '.join(suffixes)} 结尾")
        if item.target.lower() in targets:
            problems.append(f"{label} 的保存位置重复: {item.target}")
        targets.add(item.target.lower())
    return problems


def request_for(plan: AssetPlan, item: AssetItem, note: str = "", seed: int = 0) -> Request:
    prompt = "。".join(p.strip().rstrip("。") for p in (plan.style, item.prompt, note) if p.strip())
    return Request(prompt, item.width, item.height, item.transparent, item.seconds, seed)


async def plan_assets(
    session: Path, repo: Path, text: str, *, spec: ModelSpec, generators: dict[str, Generator]
) -> Path:
    from .orchestrator import _headline

    if not generators:
        raise ExecuteError("没有可用的生成器。Codex 能用时自带生图，其他的写进 generators.json")
    kinds = {g.kind for g in generators.values()}
    listing = "\n".join(f"- {g.alias}（{g.kind}）{g.note}" for g in generators.values())
    base = "\n".join(["# 需求", text, "", "# 可用的生成器", listing, "",
                      "# 项目目录树", repo_tree(repo, max_entries=200)])
    prompt, plan, problems = base, AssetPlan(), []
    progress.start(session, "assets", _headline(text))
    progress.current.stage("列素材清单")
    for attempt in range(2):
        console.print(f"  列素材清单（{spec.alias}，第 {attempt + 1} 次）")
        step = progress.current.begin("素材清单", spec.alias)
        try:
            plan = await complete_json(spec, SYSTEM["art"], prompt, AssetPlan)
        except LLMError as exc:
            progress.current.finish("failed", str(exc))
            raise
        progress.current.end(step)
        problems = validate_assets(plan, kinds)
        if not problems:
            break
        prompt = f"{base}\n\n# 上一次的结果\n{plan.model_dump_json()}\n\n# 必须修正的问题\n" + "\n".join(
            f"- {p}" for p in problems)
    if problems:
        progress.current.finish("failed", "素材清单两次都不合格")
        raise ExecuteError("素材清单两次都不合格：\n- " + "\n- ".join(problems))
    _write_json(session / ASSETS_FILE, {
        "title": _headline(text), "repo": str(repo), **plan.model_dump()})
    (session / APPROVAL_FILE).unlink(missing_ok=True)
    write_assets_md(session)
    progress.current.finish("attention", "素材清单列好了，等你确认")
    return session / ASSETS_MD


def write_assets_md(session: Path) -> None:
    data = _read_json(session / ASSETS_FILE)
    parts = [f"# 素材清单：{data['title']}", f"项目：`{data['repo']}`", f"整体风格：{data['style'] or '（未指定）'}"]
    for raw in data["items"]:
        item = AssetItem(**raw)
        size = (f"{item.width}×{item.height}" + ("，透明背景" if item.transparent else "")
                if item.kind == "image" else f"{item.seconds} 秒")
        parts.append(f"## {item.id}\n\n- 用途：{item.purpose}\n- 描述：{item.prompt}\n- 规格：{size}\n"
                     f"- 备选：{item.variants} 个\n- 保存到：`{item.target}`")
    (session / ASSETS_MD).write_text("\n\n".join(parts) + "\n", encoding="utf-8")


def approve_assets(session: Path, *, ask: Callable[[str], str] | None) -> bool:
    path = session / ASSETS_FILE
    if not path.is_file():
        raise ExecuteError("还没有素材清单，请先运行 assets plan")
    data = _read_json(path)
    problems = validate_assets(AssetPlan(**{k: data[k] for k in ("style", "items")}), {"image", "audio"})
    if problems:
        raise ExecuteError("素材清单有问题：\n- " + "\n- ".join(problems))
    if ask is None:
        if not settings.enabled("approve"):
            raise ExecuteError("没有打开自动确认")
        by = "无人值守设置"
    else:
        if ask("输入 yes 确认按这份清单生成: ").strip().lower() != "yes":
            return False
        by = "终端输入"
    write_assets_md(session)
    _write_json(session / APPROVAL_FILE, {
        "sha256": _sha256(path), "by": by, "at": datetime.now().isoformat(timespec="seconds")})
    return True


# ---------------------------------------------------------------- 检查和整理


def finish_image(raw: Path, item: AssetItem, target: Path) -> str:
    """检查、裁切缩放、重新编码后保存。返回要提醒用户的话。"""
    from PIL import Image, UnidentifiedImageError

    try:
        with Image.open(raw) as probe:
            if probe.format not in ("PNG", "JPEG", "WEBP") or probe.width * probe.height > MAX_PIXELS:
                raise AssetError("图片格式不支持，或者太大")
            image = probe.convert("RGBA")
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
        raise AssetError("图片打不开") from exc
    lows_highs = image.convert("RGB").resize((64, 64)).getextrema()
    alpha = image.getchannel("A")
    if alpha.getextrema()[1] == 0 or (
        not item.transparent and all(high - low < 6 for low, high in lows_highs)
    ):
        raise AssetError("是一张空白图")

    notes = []
    want, have = item.width / item.height, image.width / image.height
    if item.transparent:
        corners = [(0, 0), (image.width - 1, 0), (0, image.height - 1), (image.width - 1, image.height - 1)]
        if any(alpha.getpixel(c) > 8 for c in corners):
            raise AssetError("背景不是透明的")
        box = alpha.point(lambda a: 255 if a > 8 else 0).getbbox()
        assert box
        if box[0] == 0 or box[1] == 0 or box[2] == image.width or box[3] == image.height:
            notes.append("主体碰到了边缘，可能被切掉一点")
        # 透明图补边，不裁主体
        canvas = (max(image.width, round(image.height * want)), max(image.height, round(image.width / want)))
        padded = Image.new("RGBA", canvas, (0, 0, 0, 0))
        padded.paste(image, ((canvas[0] - image.width) // 2, (canvas[1] - image.height) // 2))
        image = padded
    else:
        if alpha.getextrema()[0] < 255:
            image = Image.alpha_composite(Image.new("RGBA", image.size, (255, 255, 255, 255)), image)
        crop = (min(image.width, round(image.height * want)), min(image.height, round(image.width / want)))
        if abs(want / have - 1) > 0.05:
            notes.append("比例和要求差得较多，已居中裁切")
        left, top = (image.width - crop[0]) // 2, (image.height - crop[1]) // 2
        image = image.crop((left, top, left + crop[0], top + crop[1])).convert("RGB")
    if image.width < item.width * 0.6:
        notes.append("原图比要求的小，放大后可能发虚")
    image = image.resize((item.width, item.height), Image.Resampling.LANCZOS)
    buffer = io.BytesIO()
    suffix = target.suffix.lower()
    if suffix in (".jpg", ".jpeg"):
        image.convert("RGB").save(buffer, "JPEG", quality=92)
    else:
        image.save(buffer, "WEBP" if suffix == ".webp" else "PNG", **({"quality": 92} if suffix == ".webp" else {}))
    target.write_bytes(buffer.getvalue())
    return "；".join(notes)


_AUDIO_MAGIC = {".mp3": (b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"), ".ogg": (b"OggS",), ".flac": (b"fLaC",)}


def finish_audio(raw: Path, item: AssetItem, target: Path) -> str:
    """WAV 检查时长、静音和爆音；其他格式只能确认文件类型。好不好听要人听。"""
    data = raw.read_bytes()
    if raw.suffix.lower() != target.suffix.lower():
        raise AssetError(f"生成的是 {raw.suffix}，清单要的是 {target.suffix}，请改清单里的保存位置")
    if raw.suffix.lower() != ".wav":
        if not data.startswith(_AUDIO_MAGIC[raw.suffix.lower()]) or len(data) < 2000:
            raise AssetError("音频文件是坏的")
        target.write_bytes(data)
        return "这种格式没有检查时长和音量，请听一遍"
    try:
        with wave.open(io.BytesIO(data)) as sound:
            seconds = sound.getnframes() / sound.getframerate()
            width = sound.getsampwidth()
            frames = sound.readframes(sound.getnframes())
    except (wave.Error, EOFError, ZeroDivisionError) as exc:
        raise AssetError("音频文件打不开，或不是普通的 PCM 格式") from exc
    if seconds < 0.1:
        raise AssetError("音频是空的")
    notes = []
    if width == 2:
        import array

        samples = array.array("h", frames[: len(frames) // 2 * 2])
        peak = max(max(samples), -min(samples))
        if peak < 100:
            raise AssetError("音频没有声音")
        if sum(1 for s in samples[::7] if abs(s) >= 32760) > len(samples) / 7 * 0.002:
            notes.append("有爆音")
    if abs(seconds / item.seconds - 1) > 0.2:
        notes.append(f"时长是 {seconds:.0f} 秒，要求 {item.seconds} 秒")
    target.write_bytes(data)
    return "；".join(notes)


# ---------------------------------------------------------------- 生成


def load_state(session: Path) -> dict[str, Any]:
    path = session / STATE_FILE
    return _read_json(path) if path.is_file() else {"items": {}}


def _load(session: Path) -> tuple[dict[str, Any], AssetPlan]:
    if not (session / ASSETS_FILE).is_file():
        raise ExecuteError("还没有素材清单，请先运行 assets plan")
    data = _read_json(session / ASSETS_FILE)
    approval = session / APPROVAL_FILE
    if not approval.is_file() or _read_json(approval)["sha256"] != _sha256(session / ASSETS_FILE):
        raise ExecuteError("素材清单还没有确认，或确认后又改过，请运行 assets approve")
    return data, AssetPlan(**{k: data[k] for k in ("style", "items")})


async def make_assets(
    session: Path, generators: dict[str, Generator], *, prefer: str = "",
    only: str = "", note: str = "", produce: Callable[..., Any] = generate,
) -> str:
    """生成还缺的素材。only + note 表示按意见重做其中一条。返回 done / attention。"""
    with _session_lock(session):
        data, plan = _load(session)
        state = load_state(session)
        folder = session / FOLDER
        progress.start(session, "assets", data["title"])
        progress.current.stage("生成素材")
        try:
            queues: dict[str, asyncio.Semaphore] = {}
            jobs = []
            for item in plan.items:
                if only and item.id != only:
                    continue
                info = state["items"].setdefault(item.id, {"files": [], "chosen": "", "problem": ""})
                current = [f for f in info["files"] if not f.get("replaced")]
                old = current if only else []  # 新的做好了才换掉旧的
                have = 0 if only else len(current)
                usable = [g for g in generators.values() if g.kind == item.kind]
                usable.sort(key=lambda g: g.alias != prefer)  # 指定的排前面，其他的作备用
                for _ in range(item.variants - have):
                    jobs.append(_make_one(session, folder, plan, item, info, state, usable, queues,
                                          note if only else "", produce, old))
            if only and not jobs:
                raise ExecuteError(f"清单里没有 {only}")
            await asyncio.gather(*jobs)
        except BaseException as exc:
            progress.current.finish("failed", str(exc) or "已停止")
            raise
        good = {name: [f for f in info["files"] if not f.get("replaced")]
                for name, info in state["items"].items()}
        missing = [i.id for i in plan.items if not good.get(i.id)]
        if only and state["items"][only]["problem"]:
            progress.current.finish("attention", f"{only} 重做没有成功，保留原来的")
            return "attention"
        if settings.enabled("export_assets") and not missing:
            for name, info in state["items"].items():
                info["chosen"] = info["chosen"] or good[name][0]["name"]
            _write_json(session / STATE_FILE, state)
            export_assets(session)
            progress.current.finish("done", "已生成并复制进项目")
            return "done"
        text = f"{'、'.join(missing)} 没有生成成功" if missing else "已生成，等你挑选"
        progress.current.finish("attention", text)
        return "attention" if missing else "done"


async def _make_one(
    session: Path, folder: Path, plan: AssetPlan, item: AssetItem, info: dict[str, Any],
    state: dict[str, Any], usable: list[Generator], queues: dict[str, asyncio.Semaphore],
    note: str, produce: Callable[..., Any], old: list[dict[str, Any]],
) -> None:
    if not usable:
        info["problem"] = f"没有能做 {item.kind} 的生成器"
        return
    problem = ""
    for _ in range(MAX_TRIES):
        generator = usable[0]
        # 同一个生成器一次只跑一个，不同的同时跑
        async with queues.setdefault(generator.alias, asyncio.Semaphore(1)):
            step = progress.current.begin(item.id, generator.alias)
            started = time.time()
            raw_folder = folder / "raw"
            try:
                hint = problem.lstrip("!") if problem and not problem.startswith("!") else ""
                request = request_for(plan, item, "；".join(filter(None, [note, hint and f"注意：上一次{hint}"])),
                                      seed=int(started * 1000) % 2**31)
                raw = await produce(generator, request, raw_folder)
                name = f"{item.id}-{int(started * 1000) % 10**9}{Path(item.target).suffix.lower()}"
                finish = finish_image if item.kind == "image" else finish_audio
                remark = await asyncio.to_thread(finish, raw, item, folder / name)
            except AssetError as exc:
                problem = str(exc)
                progress.current.end(step, ok=False, note=problem)
                continue
            except LLMError as exc:  # 生成器本身出问题，换一个试
                problem = "!" + str(exc)
                progress.current.end(step, ok=False, note=str(exc))
                usable = usable[1:] + usable[:1]
                continue
            progress.current.end(step, note=remark)
            for file in old:
                file["replaced"] = True
                if info["chosen"] == file["name"]:
                    info["chosen"] = ""
            info["files"].append({"name": name, "raw": raw.name, "by": generator.alias, "remark": remark,
                                  "prompt": request.prompt, "seconds": round(time.time() - started)})
            info["problem"] = ""
            _write_json(session / STATE_FILE, state)
            return
    info["problem"] = problem.lstrip("!")
    _write_json(session / STATE_FILE, state)


# ---------------------------------------------------------------- 挑选和导出


def choose(session: Path, item_id: str, name: str) -> None:
    state = load_state(session)
    info = state["items"].get(item_id) or {}
    if name and name not in [f["name"] for f in info.get("files", [])]:
        raise ExecuteError("没有这个文件")
    info["chosen"] = name
    _write_json(session / STATE_FILE, state)


def export_assets(session: Path, *, overwrite: bool = False) -> list[str]:
    """把选中的复制进项目。默认不覆盖已有文件。返回说明。"""
    data, plan = _load(session)
    repo = Path(data["repo"])
    state = load_state(session)
    report = []
    for item in plan.items:
        info = state["items"].get(item.id) or {}
        if not info.get("chosen"):
            continue
        source, target = session / FOLDER / info["chosen"], repo / item.target
        try:
            patch._refuse_links(repo, target, item.target)
        except patch.PatchError as exc:
            report.append(str(exc))
            continue
        if target.exists():
            if target.read_bytes() == source.read_bytes():
                report.append(f"{item.target} 已经是这一个")
                continue
            if not overwrite:
                report.append(f"{item.target} 已经存在，没有覆盖")
                continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        report.append(f"已复制 {item.target}")
    return report or ["还没有选中任何素材"]


def view(session: Path) -> dict[str, Any]:
    """给界面用。"""
    data = _read_json(session / ASSETS_FILE)
    state = load_state(session)
    approval = session / APPROVAL_FILE
    approved = approval.is_file() and _read_json(approval)["sha256"] == _sha256(session / ASSETS_FILE)
    return {
        "title": data["title"], "style": data["style"], "approved": approved,
        "items": [
            {**item, **{k: v for k, v in (state["items"].get(item["id"]) or {}).items() if k != "files"},
             "files": [f for f in (state["items"].get(item["id"]) or {}).get("files", [])
                       if not f.get("replaced")]}
            for item in data["items"]
        ],
    }
