from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from . import action_storage, materials, segment, storage


ANALYSIS_VERSION = action_storage.ANALYSIS_VERSION
ACTION_CONFIDENCE_PASS = 0.85
MIN_STABLE_DURATION = 1.2

_ACTIVE_TASK: dict[str, Any] | None = None
_TASK_LOCK = threading.Lock()


def compute_file_signature(path: Path) -> str:
    stat = path.stat()
    normalized = os.path.normcase(str(path.resolve()))
    return f"{normalized}|{stat.st_size}|{int(stat.st_mtime)}"


def resolve_video_path(material: dict[str, Any]) -> Path:
    raw = str(material.get("source_path") or material.get("path") or "").strip()
    if "#" in raw:
        raw = raw.split("#", 1)[0]
    return Path(raw)


def clip_bounds(material: dict[str, Any]) -> tuple[float, float]:
    duration = float(material.get("duration") or 0)
    start = float(material.get("clip_start") or 0)
    end = material.get("clip_end")
    if end is not None:
        return start, float(end)
    if "#" in str(material.get("path") or ""):
        match = re.search(r"#([\d.]+)-([\d.]+)$", str(material.get("path")))
        if match:
            return float(match.group(1)), float(match.group(2))
    return start, start + duration if duration > 0 else 0.0


def adaptive_sample_count(duration: float) -> int:
    if duration <= 3:
        return 5
    if duration <= 10:
        return 8
    if duration <= 30:
        return 14
    return min(48, max(16, int(duration // 2)))


def _run_stderr(cmd: list[str], timeout: int = 120) -> str:
    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="ignore",
        timeout=timeout,
    )
    return result.stderr or ""


def _probe_video(path: Path) -> dict[str, Any]:
    data = materials.run_ffprobe(path)
    streams = data.get("streams", [])
    video_stream = next((s for s in streams if s.get("codec_type") == "video"), {})
    duration = float(data.get("format", {}).get("duration") or video_stream.get("duration") or 0)
    return {
        "duration": round(duration, 3),
        "width": int(video_stream.get("width") or 0),
        "height": int(video_stream.get("height") or 0),
        "fps": round(materials.parse_fps(video_stream.get("avg_frame_rate")), 3),
        "rotation": int(video_stream.get("tags", {}).get("rotate") or 0),
        "vfr": bool(video_stream.get("r_frame_rate") != video_stream.get("avg_frame_rate")),
    }


def detect_scene_cuts(video: Path, duration: float, threshold: float = 0.28) -> list[float]:
    stderr = _run_stderr([
        "ffmpeg", "-v", "info", "-i", str(video),
        "-vf", f"select='gt(scene,{threshold})',showinfo",
        "-an", "-f", "null", "-",
    ])
    cuts = sorted({
        round(float(match), 3)
        for match in re.findall(r"pts_time:\s*([\d.]+)", stderr)
        if 0.0 < float(match) < duration
    })
    return cuts


def detect_black_intervals(video: Path) -> list[dict[str, Any]]:
    _, black = segment.detect_motion_and_black(video)
    return black


def _frame_hash(video: Path, timestamp: float) -> str:
    result = subprocess.run(
        [
            "ffmpeg", "-v", "error",
            "-ss", f"{max(0.0, timestamp):.3f}",
            "-i", str(video),
            "-frames:v", "1",
            "-vf", "scale=64:64,format=gray",
            "-f", "rawvideo", "-",
        ],
        capture_output=True,
        timeout=30,
    )
    if not result.stdout:
        return ""
    return hashlib.md5(result.stdout).hexdigest()


def build_motion_profile(
    video: Path,
    duration: float,
    sample_count: int,
    clip_start: float = 0.0,
    clip_end: float | None = None,
) -> list[dict[str, Any]]:
    end = clip_end if clip_end is not None else duration
    span = max(0.05, end - clip_start)
    count = max(4, sample_count)
    profile: list[dict[str, Any]] = []
    prev_hash = ""
    for index in range(count):
        t = clip_start + span * (index + 0.5) / count
        frame_hash = _frame_hash(video, t)
        motion = 0.0 if not prev_hash else (0.0 if frame_hash == prev_hash else 1.0)
        prev_hash = frame_hash or prev_hash
        profile.append({
            "t": round(t, 3),
            "motion": round(motion, 3),
            "hash": frame_hash[:12] if frame_hash else "",
        })
    return profile


def detect_freeze_intervals(profile: list[dict[str, Any]], min_span: float = 0.35) -> list[dict[str, Any]]:
    freezes: list[dict[str, Any]] = []
    if len(profile) < 2:
        return freezes
    start = profile[0]["t"]
    prev_hash = profile[0].get("hash") or ""
    for point in profile[1:]:
        current_hash = point.get("hash") or ""
        if current_hash and current_hash == prev_hash:
            continue
        end_t = point["t"]
        if prev_hash and end_t - start >= min_span:
            freezes.append({"start": round(start, 3), "end": round(end_t, 3)})
        start = point["t"]
        prev_hash = current_hash
    return freezes


def _infer_action_name(folder: str, tags: list[str]) -> str:
    text = " ".join([folder, *tags]).lower()
    rules = [
        ("按键调档", ["档位", "调节", "按钮", "模式"]),
        ("安装清洁头", ["安装", "清洁头", "对准", "插入"]),
        ("清洁牙齿", ["清洁", "牙面", "洗牙", "冲牙"]),
        ("普通刷牙", ["刷牙", "牙刷"]),
        ("吐水", ["吐水", "脏水", "吐出"]),
        ("产品旋转展示", ["旋转", "展示", "转动"]),
        ("防水展示", ["防水", "冲洗", "水流"]),
        ("套装展示", ["套装", "配件", "包装"]),
        ("痛点展示", ["痛点", "牙缝", "口气", "尴尬"]),
    ]
    for name, keywords in rules:
        if any(keyword in text for keyword in keywords):
            return name
    return folder or "画面动作"


def _stable_window(profile: list[dict[str, Any]], start_t: float, end_t: float) -> bool:
    points = [p for p in profile if start_t <= p["t"] <= end_t]
    if len(points) < 2:
        return True
    return sum(float(p.get("motion") or 0) for p in points) / len(points) < 0.2


def derive_actions(
    *,
    duration: float,
    scene_cuts: list[float],
    motion_profile: list[dict[str, Any]],
    folder: str,
    tags: list[str],
    clip_start: float = 0.0,
    clip_end: float | None = None,
) -> list[dict[str, Any]]:
    end = clip_end if clip_end is not None else duration
    span = max(0.1, end - clip_start)
    motion_points = [
        float(point["t"])
        for point in motion_profile
        if float(point.get("motion") or 0) >= 0.5
    ]
    boundaries = sorted({clip_start, end, *scene_cuts, *motion_points})
    actions: list[dict[str, Any]] = []

    for left, right in zip(boundaries, boundaries[1:]):
        window = right - left
        if window < MIN_STABLE_DURATION * 0.8:
            continue
        local_motion = [
            p for p in motion_profile
            if left <= float(p["t"]) <= right
        ]
        motion_hits = [p for p in local_motion if float(p.get("motion") or 0) >= 0.5]
        if motion_hits:
            action_start = float(motion_hits[0]["t"])
            action_end = float(motion_hits[-1]["t"])
        else:
            action_start = left + min(0.25, window * 0.15)
            action_end = right - min(0.25, window * 0.15)
        if action_end <= action_start:
            action_start = left + window * 0.2
            action_end = right - window * 0.2
        safe_in = max(left, action_start - min(0.35, window * 0.12))
        safe_out = min(right, action_end + min(0.35, window * 0.12))
        if safe_out - safe_in < MIN_STABLE_DURATION:
            continue
        stable_before = _stable_window(motion_profile, safe_in, action_start)
        stable_after = _stable_window(motion_profile, action_end, safe_out)
        confidence = 0.55
        if motion_hits:
            confidence += 0.2
        if stable_before:
            confidence += 0.1
        if stable_after:
            confidence += 0.1
        if safe_out - safe_in >= span * 0.5:
            confidence += 0.05
        confidence = round(min(0.98, confidence), 2)
        states = []
        if stable_before:
            states.append("主体进入")
        if motion_hits:
            states.append("动作进行")
        if stable_after:
            states.append("动作完成")
        actions.append({
            "name": _infer_action_name(folder, tags),
            "safe_in": round(safe_in, 3),
            "action_start": round(action_start, 3),
            "action_end": round(action_end, 3),
            "safe_out": round(safe_out, 3),
            "confidence": confidence,
            "states": states or ["稳定画面"],
        })

    if not actions:
        safe_in = clip_start
        safe_out = end
        if safe_out - safe_in >= MIN_STABLE_DURATION:
            actions.append({
                "name": _infer_action_name(folder, tags),
                "safe_in": round(safe_in, 3),
                "action_start": round(safe_in + min(0.3, span * 0.1), 3),
                "action_end": round(safe_out - min(0.3, span * 0.1), 3),
                "safe_out": round(safe_out, 3),
                "confidence": 0.72,
                "states": ["稳定画面"],
            })
    return actions


def analyze_material(material: dict[str, Any], *, force: bool = False) -> dict[str, Any]:
    material_id = int(material.get("id") or 0)
    video = resolve_video_path(material)
    if not video.exists():
        raise FileNotFoundError(f"素材文件不存在：{video}")

    signature = compute_file_signature(video)
    if not force:
        cached = action_storage.get_action_index(material_id)
        if cached and cached.get("file_signature") == signature and int(cached.get("analysis_version") or 0) >= ANALYSIS_VERSION:
            return cached

    clip_start, clip_end = clip_bounds(material)
    meta = _probe_video(video)
    duration = float(meta["duration"] or 0)
    if clip_end <= clip_start:
        clip_end = duration
    effective_duration = max(0.1, clip_end - clip_start)

    scene_cuts = [
        cut for cut in detect_scene_cuts(video, duration)
        if clip_start < cut < clip_end
    ]
    black = [
        item for item in detect_black_intervals(video)
        if item.get("start") is not None
    ]
    sample_count = adaptive_sample_count(effective_duration)
    motion_profile = build_motion_profile(
        video, duration, sample_count, clip_start=clip_start, clip_end=clip_end,
    )
    freeze_intervals = detect_freeze_intervals(motion_profile)
    actions = derive_actions(
        duration=duration,
        scene_cuts=scene_cuts,
        motion_profile=motion_profile,
        folder=str(material.get("folder") or ""),
        tags=list(material.get("tags") or []),
        clip_start=clip_start,
        clip_end=clip_end,
    )
    quality_flags: list[str] = []
    if black:
        quality_flags.append("black_frames")
    if freeze_intervals:
        quality_flags.append("freeze_frames")
    if effective_duration < MIN_STABLE_DURATION:
        quality_flags.append("too_short")

    payload = {
        "material_id": material_id,
        "file_signature": signature,
        "analysis_version": ANALYSIS_VERSION,
        "video_meta": meta,
        "actions": actions,
        "motion_profile": motion_profile,
        "scene_cuts": scene_cuts,
        "quality_flags": quality_flags,
        "black_intervals": black,
        "freeze_intervals": freeze_intervals,
        "clip_start": clip_start,
        "clip_end": clip_end,
    }
    action_storage.upsert_action_index(material_id, signature, payload)
    return payload


def pick_best_action(actions: list[dict[str, Any]], required_duration: float) -> dict[str, Any] | None:
    viable = [
        action for action in actions
        if float(action.get("safe_out") or 0) - float(action.get("safe_in") or 0) >= required_duration
    ]
    if not viable:
        return None
    viable.sort(key=lambda item: float(item.get("confidence") or 0), reverse=True)
    return viable[0]


def get_task_status() -> dict[str, Any]:
    with _TASK_LOCK:
        if not _ACTIVE_TASK:
            return {"running": False, "indexed": action_storage.count_indexed()}
        return {**_ACTIVE_TASK, "running": _ACTIVE_TASK.get("status") == "running"}


def _set_task(**fields: Any) -> None:
    global _ACTIVE_TASK
    with _TASK_LOCK:
        if _ACTIVE_TASK is None:
            _ACTIVE_TASK = {}
        _ACTIVE_TASK.update(fields)


def _is_cancelled(task_id: str) -> bool:
    return storage.is_learn_task_cancelled(task_id)


def start_batch_index(
    *,
    material_ids: list[int] | None = None,
    root: str | None = None,
    incremental: bool = True,
    force: bool = False,
) -> dict[str, Any]:
    global _ACTIVE_TASK
    with _TASK_LOCK:
        if _ACTIVE_TASK and _ACTIVE_TASK.get("status") == "running":
            return {
                "task_id": _ACTIVE_TASK.get("task_id"),
                "status": "running",
                "message": "已有动作索引任务在运行",
                **{k: _ACTIVE_TASK.get(k) for k in ("total", "done", "failed", "skipped")},
            }

    if material_ids:
        targets = []
        for mid in material_ids:
            material = storage.get_material(int(mid))
            if material:
                targets.append(material)
    else:
        targets = storage.list_materials(limit=20000, root=root or None)

    if not targets:
        raise ValueError("没有可分析的素材")

    import uuid

    task_id = f"action-{uuid.uuid4().hex[:24]}"
    storage.create_learn_task(task_id, len(targets))
    _ACTIVE_TASK = {
        "task_id": task_id,
        "status": "running",
        "total": len(targets),
        "done": 0,
        "failed": 0,
        "skipped": 0,
        "current_file": "",
        "message": "开始建立动作索引",
        "failures": [],
        "incremental": incremental,
    }
    thread = threading.Thread(
        target=_run_batch_task,
        args=(task_id, targets, incremental, force),
        daemon=True,
    )
    thread.start()
    return {"task_id": task_id, "total": len(targets), "status": "running"}


def _run_batch_task(
    task_id: str,
    materials_list: list[dict[str, Any]],
    incremental: bool,
    force: bool,
) -> None:
    total = len(materials_list)
    done = failed = skipped = 0
    failures: list[dict[str, Any]] = []
    valid_ids = {int(item["id"]) for item in materials_list if item.get("id") is not None}
    if incremental:
        action_storage.purge_stale_entries(valid_ids)

    worker_count = min(4, max(1, total))
    storage.update_learn_task(task_id, current_video="建立动作索引", message=None)

    def _process_one(material: dict[str, Any]) -> dict[str, Any]:
        mid = int(material.get("id") or 0)
        video = resolve_video_path(material)
        fname = material.get("filename") or video.name
        try:
            if incremental and not force:
                signature = compute_file_signature(video) if video.exists() else ""
                cached = action_storage.get_action_index(mid)
                if cached and cached.get("file_signature") == signature:
                    return {"status": "skipped", "filename": fname, "material_id": mid}
            analyze_material(material, force=force)
            return {"status": "done", "filename": fname, "material_id": mid}
        except Exception as exc:
            action_storage.record_failure(mid, str(video), str(exc))
            return {
                "status": "failed",
                "filename": fname,
                "material_id": mid,
                "reason": str(exc)[:200],
            }

    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        futures = {executor.submit(_process_one, material): material for material in materials_list}
        for future in as_completed(futures):
            if _is_cancelled(task_id):
                storage.update_learn_task(
                    task_id,
                    status="cancelled",
                    finished_at=storage.now_iso(),
                    message=f"用户取消，已处理 {done + failed + skipped}/{total}",
                )
                _set_task(status="cancelled", done=done, failed=failed, skipped=skipped)
                return

            result = future.result()
            status = result.get("status")
            if status == "skipped":
                skipped += 1
            elif status == "failed":
                failed += 1
                failures.append(result)
            else:
                done += 1

            _set_task(
                done=done,
                failed=failed,
                skipped=skipped,
                current_file=result.get("filename") or "",
                failures=failures[-20:],
            )
            storage.update_learn_task(
                task_id,
                done=done,
                failed=failed,
                skipped=skipped,
                current_video=result.get("filename") or "",
                message=f"动作索引 {done + skipped + failed}/{total}",
            )

    storage.update_learn_task(
        task_id,
        status="done",
        finished_at=storage.now_iso(),
        current_video=None,
        message=f"完成：分析 {done}，跳过 {skipped}，失败 {failed}",
    )
    _set_task(status="done", done=done, failed=failed, skipped=skipped, current_file="")


def cancel_active_task(task_id: str) -> bool:
    storage.update_learn_task(task_id, cancel_flag=1)
    _set_task(status="cancelling")
    return True


def reanalyze_material(material_id: int) -> dict[str, Any]:
    material = storage.get_material(int(material_id))
    if not material:
        raise FileNotFoundError("素材不存在")
    return analyze_material(material, force=True)


def save_continuity_report(storyboard_id: int, report: dict[str, Any]) -> str:
    action_storage.CONTINUITY_REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    path = action_storage.CONTINUITY_REPORTS_DIR / f"storyboard_{storyboard_id}.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return str(path)