from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from . import storage


VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm"}
DEFAULT_SCAN_WORKERS = min(16, max(4, (os.cpu_count() or 4) * 2))
SHARE_PREFLIGHT_TIMEOUT = 8

TAG_RULES: list[tuple[str, list[str]]] = [
    ("人物开场", ["人物", "真人", "达人", "口播", "开场", "出镜", "背书", "person", "people", "host", "talking", "hook"]),
    ("痛点展示", ["痛点", "牙缝", "口气", "牙黄", "脏", "问题", "尴尬", "pain", "problem"]),
    ("刷牙使用", ["刷牙", "牙刷", "普通牙刷", "brushing", "toothbrush"]),
    ("产品展示", ["产品", "单品", "外观", "包装", "套装", "展示", "product", "pack", "intro", "show"]),
    ("使用过程", ["使用", "刷牙", "洗牙", "操作", "过程", "演示", "use", "demo", "process"]),
    ("档位调节", ["档位", "调节", "模式", "按钮", "mode", "level", "button"]),
    ("气泡水花", ["气泡", "水花", "超声波", "水柱", "冲击", "bubble", "water", "splash"]),
    ("吐脏水", ["吐水", "脏水", "冲出", "污渍", "dirty", "spit"]),
    ("使用后效果", ["使用后", "效果", "对比", "干净", "清洁", "proof", "after", "clean", "result"]),
    ("达人 CTA", ["cta", "福利", "直播", "促单", "下单", "链接", "deal", "live", "buy"]),
    ("小镜头", ["小镜头", "探照", "特写", "近景", "closeup", "macro", "detail"]),
]


def parse_fps(value: str | None) -> float:
    if not value:
        return 0.0
    if "/" in value:
        numerator, denominator = value.split("/", 1)
        try:
            den = float(denominator)
            return float(numerator) / den if den else 0.0
        except ValueError:
            return 0.0
    try:
        return float(value)
    except ValueError:
        return 0.0


def run_ffprobe(path: Path) -> dict[str, Any]:
    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            # 限制分析数据量，加速网络盘探测（默认 5s/5MB → 1s/1MB 足够获取流信息）
            "-analyzeduration",
            "1000000",
            "-probesize",
            "1000000",
            "-show_streams",
            "-show_format",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        timeout=20,
    )
    if result.returncode != 0:
        error = result.stderr.decode("utf-8", errors="ignore").strip()
        raise RuntimeError(error or "ffprobe failed")
    return json.loads(result.stdout.decode("utf-8", errors="ignore"))


def infer_tags(path: Path) -> list[str]:
    text = " ".join([path.stem, path.parent.name, path.parent.parent.name]).lower()
    tags: list[str] = []
    for tag, keywords in TAG_RULES:
        if any(keyword.lower() in text for keyword in keywords):
            tags.append(tag)
    if not tags:
        tags.append(path.parent.name)
    return list(dict.fromkeys(tags))


def material_from_path(root: Path, path: Path) -> dict[str, Any]:
    data = run_ffprobe(path)
    streams = data.get("streams", [])
    video_stream = next((s for s in streams if s.get("codec_type") == "video"), {})
    has_audio = any(s.get("codec_type") == "audio" for s in streams)
    duration = float(data.get("format", {}).get("duration") or video_stream.get("duration") or 0)
    return {
        "root": str(root),
        "path": str(path),
        "filename": path.name,
        "folder": path.parent.name,
        "extension": path.suffix.lower(),
        "duration": round(duration, 3),
        "width": int(video_stream.get("width") or 0),
        "height": int(video_stream.get("height") or 0),
        "fps": round(parse_fps(video_stream.get("avg_frame_rate")), 3),
        "has_audio": 1 if has_audio else 0,
        "tags": infer_tags(path),
        "thumbnail_path": None,
    }


def material_from_clip(
    source_text: str, start: float, end: float, tags: list[str] | None = None
) -> dict[str, Any]:
    """把一条长素材的 [start, end] 区间登记为一个子 clip 素材。

    path 用合成键（源路径#起-止）保证唯一；真实文件走 source_path，渲染时只裁这段，
    不会读到区间外的穿帮镜头。
    """
    source = Path(source_text).expanduser()
    if not source.exists():
        raise FileNotFoundError(f"源视频不存在：{source}")
    start = round(float(start), 2)
    end = round(float(end), 2)
    if end <= start:
        raise ValueError("片段结束时间必须大于开始时间")

    data = run_ffprobe(source)
    streams = data.get("streams", [])
    video_stream = next((s for s in streams if s.get("codec_type") == "video"), {})
    has_audio = any(s.get("codec_type") == "audio" for s in streams)

    extra = [str(t).strip() for t in (tags or []) if str(t).strip()]
    return {
        "root": str(source.parent),
        "path": f"{source}#{start:.2f}-{end:.2f}",
        "source_path": str(source),
        "clip_start": start,
        "clip_end": end,
        "filename": f"{source.stem}_{start:.0f}-{end:.0f}s{source.suffix}",
        "folder": source.parent.name,
        "extension": source.suffix.lower(),
        "duration": round(end - start, 3),
        "width": int(video_stream.get("width") or 0),
        "height": int(video_stream.get("height") or 0),
        "fps": round(parse_fps(video_stream.get("avg_frame_rate")), 3),
        "has_audio": 1 if has_audio else 0,
        "tags": list(dict.fromkeys(infer_tags(source) + extra)),
        "thumbnail_path": None,
    }


def _file_signature(path: Path) -> str:
    st = path.stat()
    return f"{st.st_size}:{int(st.st_mtime)}"


# ── 扫描进度跟踪 ──
_scan_status: dict[str, Any] = {"total": 0, "done": 0, "running": False, "root": ""}
_scan_lock = threading.Lock()


def get_scan_status() -> dict[str, Any]:
    """返回当前扫描进度，供前端轮询"""
    with _scan_lock:
        return dict(_scan_status)


def _assert_root_reachable(root_text: str) -> None:
    """Fail fast when Windows accepts an SMB socket but the share never answers.

    UNC filesystem calls can block inside the Windows redirector for minutes. Run
    the first directory read in a disposable child process so a dead share cannot
    pin an API worker indefinitely.
    """
    if not str(root_text).strip().startswith("\\\\"):
        return
    probe = (
        "import os,sys\n"
        "try:\n"
        " iterator=os.scandir(sys.argv[1])\n"
        " next(iterator,None)\n"
        " iterator.close()\n"
        "except FileNotFoundError:\n"
        " sys.exit(2)\n"
        "except PermissionError:\n"
        " sys.exit(3)\n"
        "except OSError:\n"
        " sys.exit(4)\n"
    )
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        result = subprocess.run(
            [sys.executable, "-c", probe, root_text],
            capture_output=True,
            timeout=SHARE_PREFLIGHT_TIMEOUT,
            creationflags=creationflags,
        )
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError(
            f"共享盘连接超时（{SHARE_PREFLIGHT_TIMEOUT}秒）：{root_text}。"
            "请检查 192.168.1.7 的共享服务后重试。"
        ) from exc
    if result.returncode != 0:
        if result.returncode == 2:
            raise FileNotFoundError(f"共享目录不存在：{root_text}")
        if result.returncode == 3:
            raise PermissionError(f"没有权限访问共享目录：{root_text}")
        raise OSError(f"无法读取共享目录：{root_text}")


def scan(root_text: str, share_root: str = "", max_workers: int = 0) -> dict[str, Any]:
    _assert_root_reachable(root_text)
    root = Path(root_text).expanduser()
    if not root.exists() or not root.is_dir():
        raise FileNotFoundError(f"素材目录不存在：{root}")
    if max_workers <= 0:
        max_workers = int(os.environ.get("MATERIAL_SCAN_WORKERS") or DEFAULT_SCAN_WORKERS)

    # 共享盘根目录（用于上传后删除本地副本，渲染时调用共享盘原始文件）
    share_root_path = Path(share_root).expanduser() if share_root else None

    files = [
        path
        for path in root.rglob("*")
        if path.is_file() and path.suffix.lower() in VIDEO_EXTENSIONS
    ]

    # 预加载已有签名，跳过未变更的文件（不跑 ffprobe）
    existing_sigs = storage.get_material_signatures(str(root))

    # Phase 1: 快速签名检查 — 只跑 os.stat()，不跑 ffprobe
    # 将文件分为「跳过（已缓存）」和「需要探测」两组
    to_probe: list[tuple[Path, str]] = []  # (path, signature)
    skipped = 0
    for path in files:
        try:
            sig = _file_signature(path)
        except OSError:
            to_probe.append((path, ""))
            continue
        str_path = str(path)
        if str_path in existing_sigs and existing_sigs[str_path] == sig:
            skipped += 1
            continue
        to_probe.append((path, sig))

    # 初始化进度（跳过的文件算已完成）
    total = len(files)
    with _scan_lock:
        _scan_status["total"] = total
        _scan_status["done"] = skipped
        _scan_status["running"] = True
        _scan_status["root"] = str(root)

    _done_counter = {"n": skipped}
    _counter_lock = threading.Lock()

    # Phase 2: 并行 ffprobe（网络盘 I/O 瓶颈，多线程并行探测）
    # ffprobe 是子进程 + 网络 I/O，GIL 不影响，ThreadPoolExecutor 最适合
    def _probe_one(item: tuple[Path, str]) -> tuple[str, ...]:
        path, sig = item
        try:
            material = material_from_path(root, path)
            if share_root_path:
                try:
                    rel = path.relative_to(root)
                    material["source_path"] = str(share_root_path / rel)
                except ValueError:
                    pass
            material["file_signature"] = sig
            return ("ok", material)
        except Exception as exc:
            return ("err", str(path), str(exc))
        finally:
            with _counter_lock:
                _done_counter["n"] += 1
                with _scan_lock:
                    _scan_status["done"] = _done_counter["n"]

    probe_results: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    # 网络盘 ffprobe 是 I/O 密集型，多线程能明显缩短新素材探测时间。
    worker_count = min(max_workers, len(to_probe)) if to_probe else 1
    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        for result in executor.map(_probe_one, to_probe):
            if result[0] == "ok":
                probe_results.append(result[1])  # type: ignore[arg-type]
            else:
                errors.append({"path": result[1], "error": result[2]})

    # Phase 3: 批量写入数据库（单事务），避免每个素材单独开连接/提交
    storage.upsert_materials_bulk(probe_results)
    # 当前磁盘清单是事实来源：删除已移动/删除文件的旧数据库记录。
    # 这里只清理本地 SQLite 索引，不触碰素材源文件。
    stale_removed = storage.delete_stale_materials(
        str(root), {str(path) for path in files},
    ) if files else 0

    with _scan_lock:
        _scan_status["running"] = False

    return {
        "root": str(root),
        "found": len(files),
        "scanned": len(probe_results),
        "skipped": skipped,
        "errors": errors[:30],
        "error_count": len(errors),
        "stale_removed": stale_removed,
    }


def search_text_for_score(material: dict[str, Any]) -> str:
    parts = [
        material.get("filename", ""),
        material.get("folder", ""),
        " ".join(material.get("tags", [])),
    ]
    return re.sub(r"\s+", " ", " ".join(parts)).lower()
