from __future__ import annotations

import os
import string
from pathlib import Path
from typing import Any


VIDEO_EXTS = {
    ".mp4", ".mov", ".mkv", ".avi", ".flv", ".webm",
    ".m4v", ".ts", ".wmv", ".mpg", ".mpeg", ".3gp",
}

AUDIO_EXTS = {
    ".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".wma", ".opus",
}


def _exts_for_kind(kind: str) -> set[str]:
    if kind == "audio":
        return AUDIO_EXTS
    if kind == "all":
        return VIDEO_EXTS | AUDIO_EXTS
    return VIDEO_EXTS


def _list_drives() -> list[dict[str, Any]]:
    """Windows 盘符列表（已映射的共享盘也会显示为盘符）。"""
    drives: list[dict[str, Any]] = []
    for letter in string.ascii_uppercase:
        root = f"{letter}:\\"
        if os.path.exists(root):
            drives.append({"name": root, "path": root})
    return drives


def list_directory(path: str | None, only_dirs: bool = False, kind: str = "video") -> dict[str, Any]:
    """列出目录下的子文件夹与媒体文件。

    kind 控制文件类型：video（默认）/ audio / all。
    path 为空时返回磁盘根（"此电脑"）。未映射的共享盘（UNC）可由前端粘贴
    完整路径（如 \\\\192.168.1.7\\00）直接跳转，后端按路径读取，不复制文件。
    """
    if not path or not str(path).strip():
        return {"path": "", "parent": None, "is_root": True, "dirs": _list_drives(), "files": []}

    exts = _exts_for_kind(kind)

    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"路径不存在：{path}")
    if p.is_file():
        p = p.parent

    try:
        entries = list(os.scandir(p))
    except PermissionError as exc:
        raise PermissionError(f"无权限访问：{path}") from exc

    dirs: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []
    for entry in entries:
        try:
            if entry.is_dir(follow_symlinks=False):
                dirs.append({"name": entry.name, "path": entry.path})
            elif not only_dirs and Path(entry.name).suffix.lower() in exts:
                try:
                    size = entry.stat().st_size
                except OSError:
                    size = 0
                files.append({"name": entry.name, "path": entry.path, "size": size})
        except OSError:
            continue

    dirs.sort(key=lambda d: d["name"].lower())
    files.sort(key=lambda f: f["name"].lower())

    parent = str(p.parent)
    if parent == str(p):  # 已在盘符根（如 C:\）或 UNC 锚点，再上一级回到磁盘列表
        parent = ""

    return {
        "path": str(p),
        "parent": parent,
        "is_root": False,
        "dirs": dirs,
        "files": files[:2000],
    }
