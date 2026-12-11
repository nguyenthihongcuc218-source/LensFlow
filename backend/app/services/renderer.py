from __future__ import annotations

import json
import os
import random
import re
import shutil
import subprocess
import unicodedata
import uuid
import ctypes
from datetime import datetime
from pathlib import Path
from typing import Any

from . import storage, voice, audio, settings, script_modules


PROJECT_ROOT = Path(__file__).resolve().parents[3]
WORK_DIR = PROJECT_ROOT / "work" / "renders"
OUTPUT_DIR = PROJECT_ROOT / "outputs"

FONT_MAP: dict[str, str] = {
    "微软雅黑": "Microsoft YaHei",
    "思源黑体": "Source Han Sans CN",
    "系统默认字体": "Arial",
}

POSITION_ALIGNMENT: dict[str, int] = {
    "底部居中": 2,
    "中下位置": 2,
    "中部居中": 5,
}


def safe_name(value: str) -> str:
    value = re.sub(r"[\\/:*?\"<>|]+", "_", value.strip())
    return value or f"video_{datetime.now().strftime('%Y%m%d_%H%M%S')}"


def resolve_output_dir(value: str | None) -> Path:
    """允许用户选择本机输出目录，但拒绝写入共享盘素材目录。"""
    raw = str(value or "").strip()
    target = Path(raw).expanduser() if raw else OUTPUT_DIR
    if not target.is_absolute():
        raise RuntimeError("输出文件夹必须是本机绝对路径")
    if os.name == "nt":
        anchor = str(target.anchor or target.drive)
        drive_type = ctypes.windll.kernel32.GetDriveTypeW(anchor)
        if drive_type == 4:  # DRIVE_REMOTE
            raise RuntimeError("输出文件夹不能使用共享盘，请选择本机磁盘目录")
    target.mkdir(parents=True, exist_ok=True)
    return target


def run(cmd: list[str], cwd: Path | None = None) -> None:
    result = subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True)
    if result.returncode != 0:
        stderr = result.stderr.decode("utf-8", errors="ignore")
        raise RuntimeError(stderr.strip() or "command failed")


def ass_time(seconds: float) -> str:
    centiseconds = int(round(seconds * 100))
    cs = centiseconds % 100
    total_seconds = centiseconds // 100
    s = total_seconds % 60
    total_minutes = total_seconds // 60
    m = total_minutes % 60
    h = total_minutes // 60
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def srt_time(seconds: float) -> str:
    total_ms = max(0, int(round(float(seconds) * 1000)))
    ms = total_ms % 1000
    total_s = total_ms // 1000
    s = total_s % 60
    total_m = total_s // 60
    m = total_m % 60
    h = total_m // 60
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _subtitle_cues(storyboard: dict[str, Any]) -> list[tuple[float, float, str]]:
    cues: list[tuple[float, float, str]] = []
    for segment in storyboard.get("segments", []):
        start = float(segment.get("start", 0))
        end = float(segment.get("end", start + segment.get("duration", 1)))
        caption_parts = segment.get("caption_parts") or []
        if len(caption_parts) > 1:
            texts = [str(item.get("line") or "") for item in caption_parts]
            weights = [max(1, len(re.sub(r"\W", "", text))) for text in texts]
            total_weight = sum(weights)
            cursor = start
            for index, (caption, weight) in enumerate(zip(texts, weights)):
                caption_end = end if index == len(texts) - 1 else cursor + (end - start) * weight / total_weight
                cues.append((cursor, caption_end, caption))
                cursor = caption_end
        else:
            cues.append((start, end, str(segment.get("line", ""))))
    return cues


def storyboard_to_srt(storyboard: dict[str, Any]) -> str:
    blocks: list[str] = []
    sequence = 0
    for start, end, text in _subtitle_cues(storyboard):
        clean = str(text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
        if not clean:
            continue
        sequence += 1
        blocks.append(f"{sequence}\n{srt_time(start)} --> {srt_time(end)}\n{clean}")
    return "\n\n".join(blocks) + ("\n" if blocks else "")


def write_srt(path: Path, storyboard: dict[str, Any]) -> int:
    content = storyboard_to_srt(storyboard)
    path.write_text(content, encoding="utf-8-sig")
    return sum(1 for _, _, text in _subtitle_cues(storyboard) if str(text or "").strip())


def resolve_srt_name(output_name: str, *, fallback: str = "成片") -> str:
    raw = safe_name(re.sub(r"\.srt$", "", output_name.strip(), flags=re.I) or fallback)
    return f"{raw}.srt"


def visual_width(char: str) -> float:
    return 1.0 if unicodedata.east_asian_width(char) in {"W", "F"} else 0.55


def wrap_subtitle(text: str, max_width: float = 18.0) -> str:
    lines: list[str] = []
    current = ""
    width = 0.0
    for char in text:
        if char == "\n":
            if current:
                lines.append(current)
            current = ""
            width = 0.0
            continue
        char_width = visual_width(char)
        if current and width + char_width > max_width:
            lines.append(current)
            current = char
            width = char_width
        else:
            current += char
            width += char_width
    if current:
        lines.append(current)
    return r"\N".join(lines[:3])


def ass_escape(text: str) -> str:
    clean = text.replace("{", "").replace("}", "")
    return wrap_subtitle(clean)


def hex_to_ass_color(hex_color: str) -> str:
    hex_color = hex_color.lstrip("#")
    if len(hex_color) != 6:
        return "&H00FFFFFF"
    r = hex_color[0:2]
    g = hex_color[2:4]
    b = hex_color[4:6]
    return f"&H00{b}{g}{r}".upper()


def write_ass(
    path: Path,
    storyboard: dict[str, Any],
    width: int,
    height: int,
    subtitle_settings: dict[str, Any] | None = None,
) -> None:
    s = subtitle_settings or {}
    font_name = FONT_MAP.get(s.get("font", "微软雅黑"), "Microsoft YaHei")
    font_size = int(s.get("size", max(34, round(height * 0.035))))
    primary_color = hex_to_ass_color(s.get("color", "#ffffff"))
    outline_color = hex_to_ass_color(s.get("outline_color", "#000000"))
    outline_width = int(s.get("outline_width", 5))
    position_name = s.get("position", "底部居中")
    alignment = POSITION_ALIGNMENT.get(position_name, 2)

    if position_name == "中下位置":
        margin_v = max(120, round(height * 0.16))
    elif position_name == "中部居中":
        margin_v = round(height * 0.08)
    else:
        margin_v = max(80, round(height * 0.08))

    # 拖拽产生的自定义坐标（归一化 0-1）→ 内联 \an5\pos 覆盖预设位置
    pos_x = s.get("pos_x")
    pos_y = s.get("pos_y")
    pos_override = ""
    if isinstance(pos_x, (int, float)) and isinstance(pos_y, (int, float)):
        px = round(max(0.0, min(1.0, float(pos_x))) * width)
        py = round(max(0.0, min(1.0, float(pos_y))) * height)
        pos_override = f"{{\\an5\\pos({px},{py})}}"

    max_width = max(14.0, width / font_size * 1.6)

    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {width}",
        f"PlayResY: {height}",
        "WrapStyle: 2",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Default,{font_name},{font_size},{primary_color},&H000000FF,{outline_color},&HAA000000,1,0,0,0,100,100,0,0,1,{outline_width},0,{alignment},80,80,{margin_v},1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    for start, end, text in _subtitle_cues(storyboard):
        if not str(text or "").strip():
            continue
        lines.append(
            f"Dialogue: 0,{ass_time(start)},{ass_time(end)},Default,,0,0,0,,"
            f"{pos_override}{ass_escape(text)}"
        )
    path.write_text("\n".join(lines), encoding="utf-8-sig")


def _probe_has_audio(source: Path) -> bool:
    import subprocess

    probe = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-select_streams", "a:0",
            "-show_entries", "stream=codec_type",
            "-of", "csv=p=0",
            str(source),
        ],
        capture_output=True,
    )
    return bool(probe.stdout.decode(errors="ignore").strip())


def _write_silent_audio(target: Path, duration: float) -> None:
    run([
        "ffmpeg", "-v", "error", "-y",
        "-f", "lavfi",
        "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
        "-t", f"{max(0.05, float(duration)):.3f}",
        "-ac", "2", "-ar", "44100", "-c:a", "pcm_s16le",
        str(target),
    ])


def normalize_clip(
    source: Path,
    target: Path,
    duration: float,
    width: int,
    height: int,
    fps: int,
    keep_audio: bool = False,
    audio_target: Path | None = None,
) -> None:
    """把素材归一化为指定时长/分辨率/帧率的片段。

    素材 >= 分镜时长：截取前 duration 秒。
    素材 < 分镜时长：直接报错；匹配层和渲染前复检必须换成长素材，
                    禁止定格、循环或强行拉长造成卡顿/重复。
    """
    import subprocess, json as _json

    # 探测素材时长
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_format", "-of", "json", str(source)],
        capture_output=True,
    )
    src_dur = 0.0
    try:
        src_dur = float(_json.loads(probe.stdout.decode())["format"]["duration"])
    except Exception:
        src_dur = 0.0

    vf = (
        f"scale={width}:{height}:force_original_aspect_ratio=increase,"
        f"crop={width}:{height},fps={fps},setsar=1,format=yuv420p"
    )

    if src_dur > 0 and src_dur + 0.05 < duration:
        raise RuntimeError(
            f"素材实际只有 {src_dur:.2f} 秒，短于镜头所需 {duration:.2f} 秒；"
            "已禁止循环或定格，请在目标文件夹补充更长素材"
        )
    cmd = [
        "ffmpeg", "-v", "error", "-y",
        "-i", str(source),
        "-vf", vf,
        "-frames:v", str(max(1, round(duration * fps))),
        "-an",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
        str(target),
    ]
    run(cmd)

    if keep_audio and audio_target is not None:
        if _probe_has_audio(source):
            run([
                "ffmpeg", "-v", "error", "-y",
                "-i", str(source),
                "-t", f"{duration:.3f}",
                "-vn", "-ac", "2", "-ar", "44100", "-c:a", "pcm_s16le",
                str(audio_target),
            ])
        else:
            _write_silent_audio(audio_target, duration)


def concat_audio_files(audio_paths: list[Path], output_path: Path, work_dir: Path) -> Path | None:
    valid = [p for p in audio_paths if p and p.exists()]
    if not valid:
        return None
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if len(valid) == 1:
        shutil.copy2(valid[0], output_path)
        return output_path
    list_file = work_dir / "audio_concat.txt"
    list_file.write_text(
        "\n".join(f"file '{p.as_posix()}'" for p in valid),
        encoding="utf-8",
    )
    run([
        "ffmpeg", "-v", "error", "-y",
        "-f", "concat", "-safe", "0",
        "-i", str(list_file),
        "-c:a", "pcm_s16le",
        str(output_path),
    ])
    return output_path


def _segment_duration(segment: dict[str, Any]) -> float:
    return float(segment.get("duration") or 0) or (
        float(segment.get("end", 0)) - float(segment.get("start", 0))
    )


def _realign_segments_to_tts(
    segments: list[dict[str, Any]],
    tts_report: list[dict[str, Any]],
    original_total: float,
) -> tuple[list[dict[str, Any]], float, dict[str, Any]]:
    """Use real TTS durations as the render timeline.

    The storyboard generator estimates visual durations before speech is
    synthesized. For short sales-copy lines this often leaves several seconds
    of silent tail inside each shot. During rendering, the actual voiceover is
    the source of truth, so each clip is resized to fit its spoken line.
    """
    duration_by_id: dict[Any, float] = {}
    for item in tts_report:
        if not item.get("ok"):
            continue
        path = Path(str(item.get("path") or ""))
        if not path.exists():
            continue
        dur = voice.get_duration_seconds(path)
        if dur > 0:
            item["duration"] = round(dur, 3)
            duration_by_id[item.get("segment_id")] = dur

    if not duration_by_id:
        return segments, original_total, {
            "mode": "storyboard_timeline",
            "original_duration": round(original_total, 3),
            "render_duration": round(original_total, 3),
        }

    pause = 0.16
    desired: list[tuple[dict[str, Any], float]] = []
    for segment in segments:
        original_duration = max(0.4, _segment_duration(segment))
        tts_duration = duration_by_id.get(segment.get("id"))
        if tts_duration and tts_duration > 0:
            target_duration = max(1.0, tts_duration + pause)
        else:
            target_duration = original_duration
        desired.append((segment, target_duration))

    raw_total = round(sum(duration for _, duration in desired), 3)
    if original_total > 0 and raw_total > original_total:
        scale = original_total / raw_total
        render_target = original_total
    else:
        scale = 1.0
        render_target = raw_total or original_total

    aligned: list[dict[str, Any]] = []
    cursor = 0.0
    for index, (segment, desired_duration) in enumerate(desired):
        seg = {**segment}
        target_duration = max(0.75, desired_duration * scale)
        if index == len(desired) - 1 and render_target > 0:
            target_duration = max(0.75, render_target - cursor)
        start = round(cursor, 2)
        end = round(cursor + target_duration, 2)
        seg["start"] = start
        seg["end"] = end
        seg["duration"] = round(end - start, 2)
        aligned.append(seg)
        cursor = end

    render_total = round(cursor, 2)
    return aligned, render_total, {
        "mode": "tts_timeline",
        "original_duration": round(original_total, 3),
        "raw_voice_duration": raw_total,
        "render_duration": render_total,
        "speed_scale": round(1 / scale, 3) if scale > 0 and scale < 1 else 1.0,
        "spoken_segments": len(duration_by_id),
    }


def _speech_weight(text: str) -> float:
    """Estimate how much of one continuous narration belongs to a segment."""
    punctuation_weights = {
        "，": 0.35, ",": 0.35, "、": 0.2,
        "。": 0.8, ".": 0.8, "！": 0.8, "!": 0.8,
        "？": 0.8, "?": 0.8, "；": 0.55, ";": 0.55,
        "：": 0.35, ":": 0.35,
    }
    weight = 0.0
    for char in str(text or ""):
        if char.isspace():
            continue
        weight += punctuation_weights.get(char, 1.0)
    return max(0.25, weight)


def _realign_segments_to_continuous_tts(
    segments: list[dict[str, Any]],
    voice_duration: float,
    original_total: float,
    script_text: str = "",
) -> tuple[list[dict[str, Any]], float, dict[str, Any]]:
    """Make one continuous narration the source of truth for the video timeline.

    There is no fixed-duration compression and no artificial pause between
    storyboard segments. Visual cuts are distributed over the real narration
    duration according to each segment's spoken-text weight.
    """
    if voice_duration <= 0 or not segments:
        return segments, original_total, {
            "mode": "storyboard_timeline",
            "original_duration": round(original_total, 3),
            "render_duration": round(original_total, 3),
        }

    timeline_texts = [str(segment.get("line") or "") for segment in segments]
    authored_text = voice.normalize_script_text(script_text)
    if authored_text:
        starts: list[int] = []
        cursor = 0
        mapping_ok = True
        for segment in segments:
            line = str(segment.get("line") or "").strip()
            position = authored_text.find(line, cursor) if line else cursor
            if position < 0:
                mapping_ok = False
                break
            starts.append(position)
            cursor = position + len(line)
        if mapping_ok and len(starts) == len(segments):
            timeline_texts = [
                authored_text[start:(starts[index + 1] if index + 1 < len(starts) else len(authored_text))]
                for index, start in enumerate(starts)
            ]

    weights = [_speech_weight(text) for text in timeline_texts]
    total_weight = sum(weights) or float(len(segments))
    aligned: list[dict[str, Any]] = []
    cursor = 0.0
    for index, (segment, weight) in enumerate(zip(segments, weights)):
        seg = {**segment}
        start = cursor
        if index == len(segments) - 1:
            end = voice_duration
        else:
            end = cursor + voice_duration * weight / total_weight
        seg["start"] = round(start, 3)
        seg["end"] = round(end, 3)
        seg["duration"] = round(max(0.0, end - start), 3)
        aligned.append(seg)
        cursor = end

    render_total = round(voice_duration, 3)
    return aligned, render_total, {
        "mode": "continuous_tts_timeline",
        "original_duration": round(original_total, 3),
        "raw_voice_duration": render_total,
        "render_duration": render_total,
        "speed_scale": 1.0,
        "spoken_segments": len(segments),
        "artificial_pause": 0.0,
    }


def _render_folder_family_name(folder: str) -> str:
    value = re.sub(r"\s*-\s*副本$", "", str(folder or "").strip()).strip()
    if re.search(r"[\u4e00-\u9fff]", value):
        value = re.sub(r"\.\d+$", "", value).strip()
    return value


def _render_available_duration(material: dict[str, Any]) -> float:
    duration = float(material.get("duration") or 0)
    clip_start = float(material.get("clip_start") or 0)
    clip_end = material.get("clip_end")
    if clip_end is not None and float(clip_end) > clip_start:
        return max(0.0, float(clip_end) - clip_start)
    return max(0.0, duration)


def _render_segment_available_duration(
    segment: dict[str, Any], material: dict[str, Any]
) -> float:
    """计算用户选定的非破坏式时间段，不改写源素材。"""
    source_duration = float(material.get("duration") or 0)
    raw_start = segment.get("clip_start")
    start = float(raw_start) if raw_start is not None else float(material.get("clip_start") or 0)
    raw_end = segment.get("clip_end")
    if raw_end is not None:
        end = min(source_duration, float(raw_end)) if source_duration > 0 else float(raw_end)
    elif material.get("clip_end") is not None:
        end = float(material["clip_end"])
    else:
        end = source_duration
    return max(0.0, end - start)


def _render_material_identity(material: dict[str, Any]) -> str:
    return os.path.normcase(str(material.get("source_path") or material.get("path") or material.get("id")))


def _ensure_materials_cover_final_timeline(
    segments: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """TTS 对齐后再次复检时长，不够时只在同语义文件夹内自动换片。"""
    cache: dict[str, list[dict[str, Any]]] = {}
    used_ids: set[int] = set()
    used_sources: set[str] = set()
    changes: list[dict[str, Any]] = []
    chooser = random.SystemRandom()

    for index, segment in enumerate(segments, 1):
        material_id = int(segment.get("selected_material_id") or 0)
        current = storage.get_material(material_id) if material_id else None
        if not current:
            raise RuntimeError(f"分镜 {index} 没有有效的已选素材")
        required = max(
            0.1,
            float(segment.get("duration") or 0),
            float(segment.get("end") or 0) - float(segment.get("start") or 0),
        )
        visual_ids = [material_id]
        for value in segment.get("visual_material_ids") or []:
            extra_id = int(value or 0)
            if extra_id and extra_id not in visual_ids:
                visual_ids.append(extra_id)
        if len(visual_ids) > 1:
            piece_required = required / len(visual_ids)
            multi_materials = [storage.get_material(value) for value in visual_ids]
            if any(material is None for material in multi_materials):
                raise RuntimeError(f"分镜 {index} 的多画面素材不存在")
            for part, material in enumerate(multi_materials, 1):
                assert material is not None
                identity = _render_material_identity(material)
                available = (
                    _render_segment_available_duration(segment, material)
                    if part == 1 else _render_available_duration(material)
                )
                if available + 0.05 < piece_required:
                    raise RuntimeError(
                        f"分镜 {index} 的第{part}个画面只有 {available:.2f} 秒，"
                        f"完整台词分配后需要 {piece_required:.2f} 秒"
                    )
                if int(material["id"]) in used_ids or identity in used_sources:
                    raise RuntimeError(f"分镜 {index} 的多画面素材与前面镜头重复")
            for material in multi_materials:
                assert material is not None
                used_ids.add(int(material["id"]))
                used_sources.add(_render_material_identity(material))
            continue
        current_identity = _render_material_identity(current)
        current_available = _render_segment_available_duration(segment, current)
        current_ok = (
            current_available + 0.05 >= required
            and material_id not in used_ids
            and current_identity not in used_sources
        )
        if current_ok:
            used_ids.add(material_id)
            used_sources.add(current_identity)
            continue

        if segment.get("user_trimmed") and current_available + 0.05 < required:
            raise RuntimeError(
                f"分镜 {index} 的手动时间段只有 {current_available:.2f} 秒，"
                f"最终配音需要 {required:.2f} 秒；请扩大结束时间"
            )

        root = str(current.get("root") or "")
        if root not in cache:
            cache[root] = storage.list_materials(limit=5000, root=root or None)
        allowed_families = [str(segment.get("folder_route") or "").strip()]
        allowed_families.extend(
            str(item).strip()
            for item in segment.get("folder_alternates", [])
            if str(item).strip()
        )
        if not allowed_families[0]:
            allowed_families[0] = _render_folder_family_name(str(current.get("folder") or ""))

        replacement_pool: list[dict[str, Any]] = []
        module_id = str(segment.get("module_id") or "")
        scoped_pool = (
            script_modules.prepare_materials(cache[root])
            if module_id else cache[root]
        )
        for family in allowed_families:
            family_pool = [
                material for material in scoped_pool
                if (
                    (module_id and str(material.get("script_module_id") or "") == module_id
                     and str(material.get("folder") or "") == family)
                    or (not module_id and _render_folder_family_name(str(material.get("folder") or "")) == family)
                )
                and _render_available_duration(material) + 0.05 >= required
                and int(material["id"]) not in used_ids
                and _render_material_identity(material) not in used_sources
            ]
            if family_pool:
                replacement_pool = family_pool
                break
        if not replacement_pool:
            reason = (
                "素材时长不足"
                if current_available + 0.05 < required
                else "素材已经被前面的镜头使用"
            )
            raise RuntimeError(
                f"分镜 {index}（{segment.get('line', '')}）{reason}："
                f"文件夹“{allowed_families[0]}”需要至少 {required:.2f} 秒的未使用素材"
            )

        replacement = chooser.choice(replacement_pool)
        replacement_id = int(replacement["id"])
        segment["selected_material_id"] = replacement_id
        segment["selected_folder"] = str(replacement.get("folder") or "")
        segment["clip_start"] = 0.0
        segment.pop("clip_end", None)
        segment.pop("user_trimmed", None)
        used_ids.add(replacement_id)
        used_sources.add(_render_material_identity(replacement))
        changes.append({
            "segment_id": segment.get("id"),
            "old_material_id": material_id,
            "new_material_id": replacement_id,
            "folder": replacement.get("folder", ""),
            "required_duration": round(required, 3),
            "new_material_duration": round(_render_available_duration(replacement), 3),
        })
    return segments, changes


def render_storyboard(
    storyboard: dict[str, Any],
    output_name: str,
    output_dir: str = "",
    width: int = 1080,
    height: int = 1920,
    fps: int = 30,
    audio_settings: dict[str, Any] | None = None,
    subtitle_settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if not shutil.which("ffmpeg"):
        raise RuntimeError("未找到 ffmpeg")

    a_settings = audio_settings or {}
    s_settings = subtitle_settings or {}

    voice_enabled = a_settings.get("voice_enabled", True)
    voice_name = a_settings.get("voice_name", "普通话女声")
    voice_volume = int(a_settings.get("voice_volume", 90))
    voice_speed = int(a_settings.get("voice_speed", 100))
    source_volume = int(a_settings.get("source_volume", 0))
    music_volume = int(a_settings.get("music_volume", 0))
    bgm_path_str = a_settings.get("bgm_path", "")
    bgm_path = Path(bgm_path_str) if bgm_path_str else None

    subtitle_enabled = s_settings.get("enabled", True)

    target_output_dir = resolve_output_dir(output_dir)
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    job_dir = WORK_DIR / f"job_{stamp}_{uuid.uuid4().hex[:6]}"
    job_dir.mkdir(parents=True, exist_ok=True)
    audio_dir = job_dir / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)

    segments = [dict(segment) for segment in storyboard.get("segments", [])]
    total_duration = float(storyboard.get("duration", 0))
    if not total_duration and segments:
        total_duration = float(segments[-1].get("end", 0))

    tts_track: Path | None = None
    tts_report: list[dict[str, Any]] = []
    tts_dir: Path | None = None
    audio_sync_report: dict[str, Any] = {
        "mode": "storyboard_timeline",
        "original_duration": round(total_duration, 3),
        "render_duration": round(total_duration, 3),
    }
    if voice_enabled and voice_volume > 0:
        tts_dir = audio_dir / "tts"
        authored_script = str(storyboard.get("_script_text") or storyboard.get("script_text") or "")
        continuous_tts = voice.generate_continuous_tts(
            segments=segments,
            work_dir=tts_dir,
            voice_name=voice_name,
            speed=voice_speed,
            tts_settings=settings.get_tts_settings(),
            script_text=authored_script,
        )
        tts_report = [continuous_tts]
        if continuous_tts.get("ok"):
            continuous_path = Path(str(continuous_tts.get("path") or ""))
            continuous_duration = voice.get_duration_seconds(continuous_path)
            continuous_tts["duration"] = round(continuous_duration, 3)
            segments, total_duration, audio_sync_report = _realign_segments_to_continuous_tts(
                segments, continuous_duration, total_duration, authored_script,
            )
            if continuous_path.exists() and continuous_duration > 0:
                tts_track = continuous_path
    segments, material_duration_changes = _ensure_materials_cover_final_timeline(segments)
    audio_sync_report["material_duration_changes"] = material_duration_changes
    render_storyboard_data = {**storyboard, "duration": total_duration, "segments": segments}

    clip_paths: list[Path] = []
    source_audio_paths: list[Path] = []
    used_materials: list[dict[str, Any]] = []
    keep_source_audio = source_volume > 0

    for index, segment in enumerate(segments, 1):
        primary_id = int(segment.get("selected_material_id") or 0)
        if not primary_id:
            raise RuntimeError(f"分镜 {index} 没有选中的素材")
        material_ids = [primary_id]
        for value in segment.get("visual_material_ids") or []:
            material_id = int(value or 0)
            if material_id and material_id not in material_ids:
                material_ids.append(material_id)

        duration = float(segment.get("duration") or segment.get("end", 0) - segment.get("start", 0))
        total_frames = max(1, round(duration * fps))
        # 每个画面拿到整数帧，所有子画面帧数之和严格等于台词总帧数。
        base_frames, extra_frames = divmod(total_frames, len(material_ids))
        frame_counts = [base_frames + (1 if part < extra_frames else 0) for part in range(len(material_ids))]
        if any(frames < max(1, round(1.0 * fps)) for frames in frame_counts):
            raise RuntimeError(f"分镜 {index} 时长太短，无法容纳 {len(material_ids)} 个稳定画面")

        for part_index, (material_id, frame_count) in enumerate(zip(material_ids, frame_counts), 1):
            material = storage.get_material(material_id)
            if not material:
                raise RuntimeError(f"素材不存在：{material_id}")
            source = Path(material.get("source_path") or material["path"])
            if not source.exists():
                raise RuntimeError(f"素材文件不存在：{source}")
            piece_duration = frame_count / fps
            target = job_dir / f"clip_{index:03d}_{part_index:02d}.mp4"
            audio_target = (
                audio_dir / f"source_{index:03d}_{part_index:02d}.wav"
                if keep_source_audio else None
            )

            if part_index == 1:
                raw_start = segment.get("clip_start")
                clip_start = float(raw_start) if raw_start is not None else float(material.get("clip_start") or 0)
                raw_end = segment.get("clip_end")
                clip_end = raw_end if raw_end is not None else material.get("clip_end")
            else:
                clip_start = float(material.get("clip_start") or 0)
                clip_end = material.get("clip_end")
            available = (
                float(clip_end) - clip_start
                if clip_end is not None and float(clip_end) > clip_start
                else float(material.get("duration") or 0) - clip_start
            )
            if available + 0.02 < piece_duration:
                raise RuntimeError(
                    f"分镜 {index} 的第{part_index}个画面只有 {available:.2f} 秒，"
                    f"需要 {piece_duration:.2f} 秒"
                )

            # 只读源文件，把所需区间写入 D 盘临时目录；不循环、不定格、不变速。
            norm_source = source
            if clip_start > 0 or clip_end is not None:
                sub_clip = job_dir / f"sub_{index:03d}_{part_index:02d}.mp4"
                read_duration = available if clip_end is not None else piece_duration
                run([
                    "ffmpeg", "-v", "error", "-y",
                    "-ss", f"{clip_start:.3f}", "-i", str(source), "-t", f"{read_duration:.3f}",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                    *(["-c:a", "aac"] if keep_source_audio else ["-an"]),
                    str(sub_clip),
                ])
                norm_source = sub_clip

            normalize_clip(
                norm_source, target, piece_duration, width, height, fps,
                keep_audio=keep_source_audio, audio_target=audio_target,
            )
            clip_paths.append(target)
            if audio_target and audio_target.exists():
                source_audio_paths.append(audio_target)
            used_materials.append({
                "segment_id": segment.get("id"),
                "visual_part": part_index,
                "frames": frame_count,
                "material": material,
            })

    concat_file = job_dir / "concat.txt"
    concat_file.write_text(
        "\n".join(f"file '{path.as_posix()}'" for path in clip_paths),
        encoding="utf-8",
    )
    silent_video = job_dir / "silent.mp4"
    run([
        "ffmpeg", "-v", "error", "-y",
        "-f", "concat", "-safe", "0",
        "-i", str(concat_file),
        "-c", "copy",
        str(silent_video),
    ])

    source_track: Path | None = None
    if keep_source_audio and source_audio_paths:
        source_track_path = audio_dir / "source_track.wav"
        source_track = concat_audio_files(source_audio_paths, source_track_path, audio_dir)

    final_audio_path = job_dir / "final_audio.aac"
    has_any_audio = (tts_track is not None) or (source_track is not None) or (bgm_path and bgm_path.exists() and music_volume > 0)

    if has_any_audio:
        audio.mix_audio_tracks(
            tts_track=tts_track,
            bgm_path=bgm_path if (bgm_path and bgm_path.exists() and music_volume > 0) else None,
            source_track=source_track,
            output_path=final_audio_path,
            total_duration=total_duration,
            tts_volume=voice_volume,
            bgm_volume=music_volume,
            source_volume=source_volume,
            work_dir=audio_dir,
        )

    final_name = safe_name(output_name)
    if not final_name.lower().endswith(".mp4"):
        final_name += ".mp4"
    output_path = target_output_dir / final_name

    subtitle_failed = False

    if subtitle_enabled:
        ass_file = job_dir / "subtitles.ass"
        write_ass(ass_file, render_storyboard_data, width, height, s_settings)
        try:
            if has_any_audio:
                run([
                    "ffmpeg", "-v", "error", "-y",
                    "-i", str(silent_video),
                    "-i", str(final_audio_path),
                    "-vf", "subtitles=subtitles.ass",
                    "-map", "0:v",
                    "-map", "1:a",
                    "-shortest",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                    "-c:a", "aac", "-b:a", "192k",
                    str(output_path),
                ], cwd=job_dir)
            else:
                run([
                    "ffmpeg", "-v", "error", "-y",
                    "-i", str(silent_video),
                    "-f", "lavfi",
                    "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
                    "-vf", "subtitles=subtitles.ass",
                    "-map", "0:v",
                    "-map", "1:a",
                    "-shortest",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                    "-c:a", "aac", "-b:a", "128k",
                    str(output_path),
                ], cwd=job_dir)
        except Exception:
            subtitle_failed = True
            _mux_without_subtitles(silent_video, final_audio_path, output_path, has_any_audio)
    else:
        _mux_without_subtitles(silent_video, final_audio_path, output_path, has_any_audio)

    is_internal_output = target_output_dir.resolve() == OUTPUT_DIR.resolve()
    report = {
        "output_path": str(output_path),
        "output_url": f"/outputs/{output_path.name}" if is_internal_output else "",
        "duration": total_duration,
        "width": width,
        "height": height,
        "fps": fps,
        "segments": len(clip_paths),
        "subtitle_burn_failed": subtitle_failed,
        "subtitle_enabled": subtitle_enabled,
        "voice_enabled": voice_enabled and bool(tts_track),
        "source_audio_enabled": keep_source_audio,
        "source_audio_volume": source_volume,
        "voice_errors": [r for r in tts_report if not r.get("ok")],
        "audio_sync": audio_sync_report,
        "has_audio": has_any_audio,
        "used_materials": used_materials,
        "job_dir": str(job_dir),
    }
    (job_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def _mux_without_subtitles(
    video: Path,
    audio: Path | None,
    output: Path,
    has_audio: bool,
) -> None:
    if has_audio and audio and audio.exists():
        run([
            "ffmpeg", "-v", "error", "-y",
            "-i", str(video),
            "-i", str(audio),
            "-map", "0:v",
            "-map", "1:a",
            "-shortest",
            "-c:v", "copy",
            "-c:a", "aac", "-b:a", "192k",
            str(output),
        ])
    else:
        run([
            "ffmpeg", "-v", "error", "-y",
            "-i", str(video),
            "-f", "lavfi",
            "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
            "-map", "0:v",
            "-map", "1:a",
            "-shortest",
            "-c:v", "copy",
            "-c:a", "aac", "-b:a", "128k",
            str(output),
        ])
