from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any


def _run_stderr(cmd: list[str]) -> str:
    result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="ignore")
    return result.stderr or ""


def get_duration(video_path: Path) -> float:
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", str(video_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="ignore",
    )
    try:
        return float(json.loads(result.stdout)["format"]["duration"])
    except Exception:
        return 0.0


def detect_silences(video_path: Path, noise_db: int = -30, min_silence: float = 0.4) -> list[dict[str, Any]]:
    """静音段（口播素材里常对应卡壳/重来/换位/停顿）。"""
    out = _run_stderr([
        "ffmpeg", "-v", "info", "-i", str(video_path),
        "-af", f"silencedetect=noise={noise_db}dB:d={min_silence}",
        "-vn", "-f", "null", "-",
    ])
    starts = [float(m) for m in re.findall(r"silence_start:\s*(-?[\d.]+)", out)]
    ends = [float(m) for m in re.findall(r"silence_end:\s*(-?[\d.]+)", out)]
    silences: list[dict[str, Any]] = []
    for i, s in enumerate(starts):
        end = ends[i] if i < len(ends) else None
        silences.append({"start": round(max(0.0, s), 2), "end": round(end, 2) if end is not None else None})
    return silences


def detect_motion_and_black(
    video_path: Path, scene_threshold: float = 0.4
) -> tuple[list[float], list[dict[str, Any]]]:
    """画面突变点（手入画/抖动/换位/掉落）+ 黑帧段（遮挡/掐头去尾）。"""
    out = _run_stderr([
        "ffmpeg", "-v", "info", "-i", str(video_path),
        "-vf", f"blackdetect=d=0.1:pic_th=0.98,select='gt(scene,{scene_threshold})',showinfo",
        "-an", "-f", "null", "-",
    ])
    spikes = sorted({round(float(m), 2) for m in re.findall(r"pts_time:\s*([\d.]+)", out)})
    black: list[dict[str, Any]] = []
    starts = re.findall(r"black_start:\s*([\d.]+)", out)
    ends = re.findall(r"black_end:\s*([\d.]+)", out)
    for i, s in enumerate(starts):
        end = ends[i] if i < len(ends) else None
        black.append({"start": round(float(s), 2), "end": round(float(end), 2) if end is not None else None})
    return spikes, black


def _voiced_intervals(silences: list[dict[str, Any]], total: float) -> list[tuple[float, float]]:
    """静音的补集 = 有声（说话）区间。"""
    points = sorted(
        (s["start"], s["end"] if s["end"] is not None else total) for s in silences
    )
    voiced: list[tuple[float, float]] = []
    cursor = 0.0
    for start, end in points:
        if start > cursor:
            voiced.append((round(cursor, 2), round(start, 2)))
        cursor = max(cursor, end)
    if cursor < total:
        voiced.append((round(cursor, 2), round(total, 2)))
    return voiced


def segment_take(
    video_path: str,
    min_segment: float = 1.0,
    scene_threshold: float = 0.3,
    noise_db: int = -30,
    min_silence: float = 0.4,
) -> dict[str, Any]:
    """一镜到底长镜头 → 候选可用窗口 + 可疑穿帮段。

    纯本地 FFmpeg 信号，不调用任何模型、不花 token：
    - 用静音切出"说话"区间；
    - 在区间内按画面突变点再切；
    - 太短 / 命中黑帧 / 紧贴突变边界的片段标记为 suspect（可疑穿帮）。
    """
    video = Path(video_path)
    if not video.exists():
        raise FileNotFoundError(f"视频不存在：{video_path}")

    duration = get_duration(video)
    if duration <= 0:
        raise RuntimeError("无法读取视频时长，可能不是有效视频文件")

    silences = detect_silences(video, noise_db, min_silence)
    spikes, black = detect_motion_and_black(video, scene_threshold)

    voiced = _voiced_intervals(silences, duration) if silences else [(0.0, round(duration, 2))]

    def in_black(a: float, b: float) -> bool:
        for blk in black:
            bs = blk["start"]
            be = blk["end"] if blk["end"] is not None else duration
            if a < be and bs < b:
                return True
        return False

    segments: list[dict[str, Any]] = []
    for vs, ve in voiced:
        cuts = sorted({vs, ve, *(t for t in spikes if vs < t < ve)})
        for a, b in zip(cuts, cuts[1:]):
            dur = round(b - a, 2)
            if dur <= 0:
                continue
            # 注意：片段本就在突变点处切开，故"边界是突变点"对每段都成立，
            # 不作为可疑信号。真正的可疑信号是过短碎片与黑帧。
            flags: list[str] = []
            if dur < min_segment:
                flags.append("too_short")
            if in_black(a, b):
                flags.append("black")
            segments.append({
                "start": a,
                "end": b,
                "duration": dur,
                "flags": flags,
                "suspect": bool(flags),
            })

    usable = [s for s in segments if not s["suspect"]]
    return {
        "video": str(video),
        "duration": round(duration, 2),
        "segment_count": len(segments),
        "usable_count": len(usable),
        "segments": segments,
        "silences": silences,
        "motion_spikes": spikes,
        "black": black,
    }
