from __future__ import annotations

import math
import re
from typing import Any

from . import action_index, action_storage, storage


ACTION_CONFIDENCE_PASS = action_index.ACTION_CONFIDENCE_PASS
MIN_STABLE_DURATION = action_index.MIN_STABLE_DURATION
MAX_VISUALS_DEFAULT = 3
MAX_VISUALS_LONG = 5

PAIN_KEYWORDS = ["塞牙", "口气", "刷不到", "尴尬", "不适", "牙黄", "牙缝", "盲区", "后槽牙", "残渣", "脏水"]
PAIN_EVIDENCE_TAGS = ["痛点", "痛点展示", "吐脏水", "使用后效果", "刷牙使用", "小镜头"]
SOLUTION_TAGS = ["使用过程", "清洁牙齿", "气泡水花", "档位调节", "产品展示"]


def _segment_required_duration(segment: dict[str, Any]) -> float:
    return max(
        0.1,
        float(segment.get("required_material_duration") or segment.get("duration") or 0),
        float(segment.get("end") or 0) - float(segment.get("start") or 0),
    )


def _material_source_key(material: dict[str, Any]) -> str:
    return str(material.get("source_path") or material.get("path") or material.get("id") or "")


def _segment_clip_range(segment: dict[str, Any], material: dict[str, Any]) -> tuple[float, float]:
    start = float(segment.get("clip_start") if segment.get("clip_start") is not None else material.get("clip_start") or 0)
    source_duration = float(material.get("duration") or 0)
    if segment.get("clip_end") is not None:
        end = float(segment["clip_end"])
    elif material.get("clip_end") is not None:
        end = float(material["clip_end"])
    else:
        end = source_duration
    return start, end


def _action_status(confidence: float, issues: list[dict[str, Any]]) -> str:
    if any(item.get("level") == "error" for item in issues):
        return "red"
    if confidence < ACTION_CONFIDENCE_PASS or any(item.get("level") == "warning" for item in issues):
        return "yellow"
    return "green"


def check_segment_action(
    segment: dict[str, Any],
    material: dict[str, Any],
    *,
    index_data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    required = _segment_required_duration(segment)
    index_data = index_data or action_storage.get_action_index(int(material.get("id") or 0))
    issues: list[dict[str, Any]] = []
    clip_start, clip_end = _segment_clip_range(segment, material)
    available = max(0.0, clip_end - clip_start)

    action = None
    confidence = 0.0
    if index_data:
        action = action_index.pick_best_action(index_data.get("actions") or [], required)
        if action:
            confidence = float(action.get("confidence") or 0)
            safe_in = float(action.get("safe_in") or 0)
            safe_out = float(action.get("safe_out") or 0)
            if clip_start + 0.02 < safe_in or clip_end - 0.02 > safe_out:
                issues.append({
                    "level": "warning",
                    "code": "trim_outside_safe_zone",
                    "message": f"裁剪区间 {clip_start:.2f}–{clip_end:.2f}s 超出安全区间 {safe_in:.2f}–{safe_out:.2f}s",
                })
            action_start = float(action.get("action_start") or safe_in)
            action_end = float(action.get("action_end") or safe_out)
            if clip_end > action_start + 0.05 and clip_end < action_end - 0.05:
                issues.append({
                    "level": "error",
                    "code": "cut_during_action",
                    "message": "切出点位于动作进行中",
                })
            if clip_start > action_start + 0.05 and clip_start < action_end - 0.05:
                issues.append({
                    "level": "error",
                    "code": "cut_into_action",
                    "message": "切入点位于动作进行中",
                })
        else:
            issues.append({
                "level": "error",
                "code": "no_complete_action",
                "message": f"没有覆盖 {required:.2f}s 的完整动作区间",
            })
            confidence = 0.4
    else:
        issues.append({
            "level": "warning",
            "code": "missing_action_index",
            "message": "尚未建立动作索引，无法验证动作完整性",
        })
        confidence = 0.5

    if available + 0.02 < required:
        issues.append({
            "level": "error",
            "code": "insufficient_duration",
            "message": f"素材可用 {available:.2f}s，需要 {required:.2f}s",
        })

    status = _action_status(confidence, issues)
    return {
        "status": status,
        "confidence": round(confidence, 3),
        "required_duration": round(required, 3),
        "available_duration": round(available, 3),
        "suggested_clip_start": round(float(action.get("safe_in") or clip_start), 3) if action else round(clip_start, 3),
        "suggested_clip_end": round(float(action.get("safe_out") or clip_end), 3) if action else round(clip_end, 3),
        "action_name": str(action.get("name") or "") if action else "",
        "cut_reason": "动作完成后自然切出" if status == "green" else issues[0]["message"] if issues else "",
        "issues": issues,
        "action": action,
    }


def apply_action_trim_to_segment(
    segment: dict[str, Any],
    material: dict[str, Any],
    *,
    index_data: dict[str, Any] | None = None,
    force: bool = False,
) -> dict[str, Any]:
    if segment.get("user_trimmed") and not force:
        return check_segment_action(segment, material, index_data=index_data)

    required = _segment_required_duration(segment)
    index_data = index_data or action_storage.get_action_index(int(material.get("id") or 0))
    action = action_index.pick_best_action((index_data or {}).get("actions") or [], required)
    if not action:
        check = check_segment_action(segment, material, index_data=index_data)
        segment["action_status"] = check["status"]
        segment["action_confidence"] = check["confidence"]
        segment["action_issues"] = check["issues"]
        return check

    safe_in = float(action["safe_in"])
    safe_out = float(action["safe_out"])
    usable = safe_out - safe_in
    clip_start = safe_in
    clip_end = safe_out if usable <= required + 0.2 else safe_in + required
    segment["clip_start"] = round(clip_start, 3)
    segment["clip_end"] = round(clip_end, 3)
    segment["action_status"] = "green" if float(action.get("confidence") or 0) >= ACTION_CONFIDENCE_PASS else "yellow"
    segment["action_confidence"] = float(action.get("confidence") or 0)
    segment["action_name"] = str(action.get("name") or "")
    segment["action_cut_reason"] = "动作完整，按安全区间自动裁剪"
    segment["action_safe_in"] = round(safe_in, 3)
    segment["action_safe_out"] = round(safe_out, 3)
    check = check_segment_action(segment, material, index_data=index_data)
    segment["action_issues"] = check["issues"]
    segment["action_status"] = check["status"]
    return check


def apply_action_analysis_to_storyboard(storyboard: dict[str, Any]) -> dict[str, Any]:
    segments = storyboard.get("segments") or []
    for segment in segments:
        material_id = int(segment.get("selected_material_id") or 0)
        if not material_id:
            continue
        material = storage.get_material(material_id)
        if not material:
            continue
        apply_action_trim_to_segment(segment, material)
    storyboard["action_analysis_applied"] = True
    return storyboard


def score_adjacent_continuity(
    left_segment: dict[str, Any],
    right_segment: dict[str, Any],
    left_material: dict[str, Any],
    right_material: dict[str, Any],
) -> dict[str, Any]:
    score = 100.0
    issues: list[dict[str, Any]] = []

    if int(left_material.get("id") or 0) == int(right_material.get("id") or 0):
        score -= 45
        issues.append({"level": "error", "code": "duplicate_material", "message": "相邻镜头使用同一素材"})

    left_source = _material_source_key(left_material)
    right_source = _material_source_key(right_material)
    if left_source and left_source == right_source:
        score -= 35
        issues.append({"level": "error", "code": "duplicate_source", "message": "相邻镜头来自同一源文件"})

    left_folder = str(left_material.get("folder") or "")
    right_folder = str(right_material.get("folder") or "")
    if left_folder and right_folder and left_folder == right_folder:
        score -= 8
        issues.append({"level": "warning", "code": "same_folder", "message": "相邻镜头来自同一文件夹，注意跳切"})

    left_end = float(left_segment.get("clip_end") or left_material.get("duration") or 0)
    right_start = float(right_segment.get("clip_start") or 0)
    if abs(left_end - right_start) < 0.2 and left_source == right_source:
        score -= 20
        issues.append({"level": "warning", "code": "near_duplicate_range", "message": "相邻镜头裁切区间过于接近"})

    left_tags = set(left_material.get("tags") or [])
    right_tags = set(right_material.get("tags") or [])
    if "人物开场" in left_tags and "人物开场" in right_tags:
        score -= 6

    left_index = action_storage.get_action_index(int(left_material.get("id") or 0)) or {}
    right_index = action_storage.get_action_index(int(right_material.get("id") or 0)) or {}
    if "freeze_frames" in (left_index.get("quality_flags") or []):
        score -= 12
        issues.append({"level": "warning", "code": "freeze_left", "message": "前镜头含冻结帧风险"})
    if "freeze_frames" in (right_index.get("quality_flags") or []):
        score -= 12
        issues.append({"level": "warning", "code": "freeze_right", "message": "后镜头含冻结帧风险"})
    if "black_frames" in (left_index.get("quality_flags") or []) or "black_frames" in (right_index.get("quality_flags") or []):
        score -= 15
        issues.append({"level": "error", "code": "black_frames", "message": "相邻镜头存在黑帧风险"})

    score = max(0.0, round(score, 1))
    return {"score": score, "issues": issues, "ok": score >= 70 and not any(i["level"] == "error" for i in issues)}


def _is_pain_line(line: str) -> bool:
    return any(keyword in line for keyword in PAIN_KEYWORDS)


def _line_has_evidence(material: dict[str, Any], line: str) -> bool:
    tags = [str(tag) for tag in (material.get("tags") or [])]
    folder = str(material.get("folder") or "")
    text = " ".join([line, folder, *tags])
    if any(keyword in text for keyword in PAIN_KEYWORDS):
        return True
    return any(tag in PAIN_EVIDENCE_TAGS for tag in tags)


def check_pain_point_coverage(storyboard: dict[str, Any]) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    for segment in storyboard.get("segments") or []:
        line = str(segment.get("line") or "")
        if not _is_pain_line(line):
            continue
        material_id = int(segment.get("selected_material_id") or 0)
        material = storage.get_material(material_id) if material_id else None
        duration = _segment_required_duration(segment)
        if not material:
            issues.append({
                "level": "error",
                "segment_id": segment.get("id"),
                "code": "pain_missing_material",
                "message": f"痛点台词「{line[:24]}」缺少对应画面",
            })
            continue
        if not _line_has_evidence(material, line):
            issues.append({
                "level": "error",
                "segment_id": segment.get("id"),
                "code": "pain_missing_evidence",
                "message": f"痛点台词「{line[:24]}」未匹配到痛点/原因/结果证据画面",
            })
        elif duration < 2.0:
            issues.append({
                "level": "warning",
                "segment_id": segment.get("id"),
                "code": "pain_short_duration",
                "message": f"痛点画面仅 {duration:.1f}s，建议不少于 2 秒",
            })
    return issues


def _allocate_integer_frames(duration: float, fps: int) -> int:
    return max(1, int(round(duration * fps)))


def export_preflight(storyboard: dict[str, Any], *, fps: int = 30) -> dict[str, Any]:
    fps = max(15, min(60, int(fps)))
    issues: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    segments_report: list[dict[str, Any]] = []
    used_sources: set[str] = set()
    used_material_ids: set[int] = set()
    total_frames = 0
    duplicate_pairs: list[dict[str, Any]] = []

    for index, segment in enumerate(storyboard.get("segments") or [], 1):
        material_id = int(segment.get("selected_material_id") or 0)
        material = storage.get_material(material_id) if material_id else None
        required = _segment_required_duration(segment)
        frame_count = _allocate_integer_frames(required, fps)
        total_frames += frame_count

        seg_report: dict[str, Any] = {
            "segment_id": segment.get("id"),
            "index": index,
            "line": segment.get("line", ""),
            "frame_count": frame_count,
            "required_duration": round(required, 3),
        }

        if not material:
            item = {
                "level": "error",
                "segment_id": segment.get("id"),
                "code": "missing_material",
                "message": f"镜头 {index} 未选择素材",
            }
            issues.append(item)
            seg_report["issues"] = [item]
            segments_report.append(seg_report)
            continue

        action_check = check_segment_action(segment, material)
        seg_report.update({
            "action_status": action_check["status"],
            "action_confidence": action_check["confidence"],
            "clip_start": action_check["suggested_clip_start"],
            "clip_end": action_check["suggested_clip_end"],
        })
        for issue in action_check["issues"]:
            bucket = issues if issue["level"] == "error" else warnings
            bucket.append({**issue, "segment_id": segment.get("id"), "index": index})

        source_key = _material_source_key(material)
        if material_id in used_material_ids:
            item = {
                "level": "error",
                "segment_id": segment.get("id"),
                "code": "duplicate_material",
                "message": f"镜头 {index} 重复使用素材 #{material_id}",
            }
            issues.append(item)
        if source_key in used_sources:
            item = {
                "level": "error",
                "segment_id": segment.get("id"),
                "code": "duplicate_source",
                "message": f"镜头 {index} 重复使用同一源文件",
            }
            issues.append(item)
        used_material_ids.add(material_id)
        used_sources.add(source_key)

        visual_ids = [int(v) for v in (segment.get("visual_material_ids") or []) if int(v or 0)]
        if len(visual_ids) > 1:
            piece_frames = _allocate_integer_frames(required / len(visual_ids), fps)
            if piece_frames < math.ceil(MIN_STABLE_DURATION * fps):
                warnings.append({
                    "level": "warning",
                    "segment_id": segment.get("id"),
                    "code": "short_multi_visual",
                    "message": f"镜头 {index} 多画面子片段不足 {MIN_STABLE_DURATION:.1f}s",
                })
            seg_report["visual_frame_counts"] = [piece_frames] * len(visual_ids)

        segments_report.append(seg_report)

    for index in range(len(storyboard.get("segments") or []) - 1):
        left = storyboard["segments"][index]
        right = storyboard["segments"][index + 1]
        left_material = storage.get_material(int(left.get("selected_material_id") or 0))
        right_material = storage.get_material(int(right.get("selected_material_id") or 0))
        if not left_material or not right_material:
            continue
        continuity = score_adjacent_continuity(left, right, left_material, right_material)
        duplicate_pairs.append({
            "left_segment_id": left.get("id"),
            "right_segment_id": right.get("id"),
            "score": continuity["score"],
            "issues": continuity["issues"],
        })
        for issue in continuity["issues"]:
            bucket = issues if issue["level"] == "error" else warnings
            bucket.append({
                **issue,
                "left_segment_id": left.get("id"),
                "right_segment_id": right.get("id"),
            })

    pain_issues = check_pain_point_coverage(storyboard)
    for issue in pain_issues:
        if issue["level"] == "error":
            issues.append(issue)
        else:
            warnings.append(issue)

    timeline_duration = float(storyboard.get("duration") or 0)
    expected_frames = _allocate_integer_frames(timeline_duration, fps) if timeline_duration > 0 else total_frames
    frame_delta = abs(total_frames - expected_frames)
    if frame_delta > 1:
        warnings.append({
            "level": "warning",
            "code": "frame_timeline_drift",
            "message": f"分配总帧数 {total_frames} 与配音时间轴 {expected_frames} 相差 {frame_delta} 帧",
        })

    blocking = [item for item in issues if item.get("level") == "error"]
    report = {
        "ok": not blocking,
        "can_export": not blocking,
        "fps": fps,
        "total_frames": total_frames,
        "expected_frames": expected_frames,
        "error_count": len(blocking),
        "warning_count": len(warnings),
        "errors": blocking,
        "warnings": warnings,
        "segments": segments_report,
        "continuity_pairs": duplicate_pairs,
        "pain_issues": pain_issues,
    }
    storyboard_id = int(storyboard.get("id") or 0)
    if storyboard_id:
        action_index.save_continuity_report(storyboard_id, report)
    return report


def continuity_check_storyboard(storyboard: dict[str, Any]) -> dict[str, Any]:
    segments = storyboard.get("segments") or []
    pair_reports: list[dict[str, Any]] = []
    segment_reports: list[dict[str, Any]] = []

    for segment in segments:
        material_id = int(segment.get("selected_material_id") or 0)
        material = storage.get_material(material_id) if material_id else None
        if not material:
            continue
        segment_reports.append({
            "segment_id": segment.get("id"),
            **check_segment_action(segment, material),
        })

    for index in range(len(segments) - 1):
        left = segments[index]
        right = segments[index + 1]
        left_material = storage.get_material(int(left.get("selected_material_id") or 0))
        right_material = storage.get_material(int(right.get("selected_material_id") or 0))
        if not left_material or not right_material:
            continue
        pair_reports.append({
            "left_segment_id": left.get("id"),
            "right_segment_id": right.get("id"),
            **score_adjacent_continuity(left, right, left_material, right_material),
        })

    return {
        "segments": segment_reports,
        "pairs": pair_reports,
        "pain_issues": check_pain_point_coverage(storyboard),
    }