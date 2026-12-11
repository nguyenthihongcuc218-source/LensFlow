from __future__ import annotations

import random
from pathlib import Path
from typing import Any


AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".wma", ".opus"}

# 结构模板 → 情绪关键词（匹配 BGM 文件名/所在文件夹名，中英文混合）
MOOD_KEYWORDS: dict[str, list[str]] = {
    "带货种草": ["欢快", "轻快", "活力", "种草", "上头", "甜", "pop", "happy", "upbeat", "bright", "cheer"],
    "测评讲解": ["舒缓", "轻音乐", "讲解", "平静", "温馨", "background", "calm", "light", "soft", "lofi", "chill"],
    "直播引流": ["激昂", "动感", "热闹", "嗨", "劲", "节奏", "energetic", "edm", "dance", "drive", "power", "beat"],
}


def scan_bgm_library(root: str) -> list[Path]:
    base = Path(root)
    if not base.exists():
        raise FileNotFoundError(f"BGM 库目录不存在：{root}")
    if base.is_file():
        return [base] if base.suffix.lower() in AUDIO_EXTS else []
    files: list[Path] = []
    for p in base.rglob("*"):
        try:
            if p.is_file() and p.suffix.lower() in AUDIO_EXTS:
                files.append(p)
        except OSError:
            continue
    return files


def _match_score(path: Path, keywords: list[str]) -> int:
    haystack = f"{path.parent.name} {path.stem}".lower()
    return sum(1 for kw in keywords if kw.lower() in haystack)


def auto_select_bgm(
    root: str,
    structure_template: str = "带货种草",
    duration_seconds: int = 40,
    exclude: str | None = None,
) -> dict[str, Any]:
    """从 BGM 库按模板情绪自动挑一首。

    优先匹配情绪关键词（文件名/文件夹名）；没有命中则随机兜底，保证"自动"总能给出结果。
    exclude 用于换一首时避开当前曲目。
    """
    files = scan_bgm_library(root)
    if not files:
        return {"bgm_path": "", "matched_by": "empty", "candidates": 0, "library_size": 0}

    keywords = MOOD_KEYWORDS.get(structure_template, [])
    scored = [(p, _match_score(p, keywords)) for p in files]
    best = max((s for _, s in scored), default=0)
    if best > 0:
        pool = [p for p, s in scored if s == best]
        matched_by = "mood"
    else:
        pool = files
        matched_by = "random"

    if exclude:
        ex = Path(exclude)
        narrowed = [p for p in pool if p != ex]
        if narrowed:
            pool = narrowed

    choice = random.choice(pool)
    return {
        "bgm_path": str(choice),
        "matched_by": matched_by,
        "candidates": len(pool),
        "library_size": len(files),
    }
