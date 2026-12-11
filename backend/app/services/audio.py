from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from .voice import get_duration_seconds


def _atempo_chain(ratio: float) -> str:
    """Build an ffmpeg atempo chain for ratios above a single filter's sweet spot."""
    ratio = max(0.5, min(4.0, float(ratio)))
    parts: list[float] = []
    while ratio > 2.0:
        parts.append(2.0)
        ratio /= 2.0
    parts.append(ratio)
    return ",".join(f"atempo={part:.3f}" for part in parts if abs(part - 1.0) > 0.03)


def run_ffmpeg(cmd: list[str], cwd: Path | None = None) -> None:
    result = subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True)
    if result.returncode != 0:
        stderr = result.stderr.decode("utf-8", errors="ignore")
        raise RuntimeError(stderr.strip() or "ffmpeg command failed")


def build_tts_track(
    tts_items: list[dict[str, Any]],
    segments: list[dict[str, Any]],
    total_duration: float,
    output_path: Path,
    work_dir: Path,
) -> Path:
    """构建完整 TTS 音轨：静音底 + 各段 TTS 按时间轴叠加。

    关键：用单次 amix（normalize=0）而非链式 amix，避免每叠加一段音量减半。
    """
    output_path.parent.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)

    silent = work_dir / "silence_base.wav"
    run_ffmpeg([
        "ffmpeg", "-v", "error", "-y",
        "-f", "lavfi",
        "-i", f"anullsrc=channel_layout=stereo:sample_rate=44100",
        "-t", f"{total_duration:.3f}",
        "-c:a", "pcm_s16le",
        str(silent),
    ])

    inputs: list[str] = ["-i", str(silent)]
    filter_parts: list[str] = []
    mix_labels: list[str] = ["[0:a]"]
    overlay_idx = 1

    for item in tts_items:
        if not item.get("ok"):
            continue
        audio_path = Path(item["path"])
        if not audio_path.exists():
            continue
        segment = next((s for s in segments if s.get("id") == item["segment_id"]), None)
        if segment is None:
            continue
        start = float(segment.get("start", 0))

        # TTS 超过分镜时长时加速对齐
        tts_dur = get_duration_seconds(audio_path)
        seg_dur = float(segment.get("duration", 0)) or (float(segment.get("end", 0)) - start)
        atempo_filter = ""
        if tts_dur > seg_dur > 0 and tts_dur > 0.5:
            tempo = _atempo_chain(tts_dur / seg_dur)
            if tempo:
                atempo_filter = f",{tempo}"

        delay_ms = int(round(start * 1000))
        inputs += ["-i", str(audio_path)]
        cur_label = f"in{overlay_idx}"
        filter_parts.append(f"[{overlay_idx}:a]adelay={delay_ms}|{delay_ms}{atempo_filter}[{cur_label}]")
        mix_labels.append(f"[{cur_label}]")
        overlay_idx += 1

    if overlay_idx == 1:
        import shutil
        shutil.copy2(silent, output_path)
        return output_path

    # 单次 amix，normalize=0 防止音量被 N 等分
    n_inputs = len(mix_labels)
    final_label = "mixed_out"
    mix_input_str = "".join(mix_labels)
    filter_parts.append(f"{mix_input_str}amix=inputs={n_inputs}:duration=first:normalize=0[{final_label}]")

    filter_complex = ";".join(filter_parts)
    cmd = [
        "ffmpeg", "-v", "error", "-y",
        *inputs,
        "-filter_complex", filter_complex,
        "-map", f"[{final_label}]",
        "-t", f"{total_duration:.3f}",
        "-c:a", "pcm_s16le",
        str(output_path),
    ]
    run_ffmpeg(cmd)
    return output_path


def mix_audio_tracks(
    tts_track: Path | None,
    bgm_path: Path | None,
    source_track: Path | None,
    output_path: Path,
    total_duration: float,
    tts_volume: int = 90,
    bgm_volume: int = 18,
    source_volume: int = 20,
    work_dir: Path | None = None,
) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)

    inputs: list[str] = []
    labels: list[str] = []
    filter_parts: list[str] = []
    idx = 0

    if tts_track and tts_track.exists() and tts_volume > 0:
        inputs += ["-i", str(tts_track)]
        gain = _volume_to_db(tts_volume)
        filter_parts.append(f"[{idx}:a]volume={gain}[tts]")
        labels.append("[tts]")
        idx += 1

    if source_track and source_track.exists() and source_volume > 0:
        inputs += ["-i", str(source_track)]
        gain = _volume_to_db(source_volume)
        filter_parts.append(f"[{idx}:a]volume={gain}[src]")
        labels.append("[src]")
        idx += 1

    if bgm_path and bgm_path.exists() and bgm_volume > 0:
        inputs += ["-i", str(bgm_path)]
        gain = _volume_to_db(bgm_volume)
        filter_parts.append(f"[{idx}:a]volume={gain},aloop=loop=-1:size=2e09[bgm]")
        labels.append("[bgm]")
        idx += 1

    if not labels:
        run_ffmpeg([
            "ffmpeg", "-v", "error", "-y",
            "-f", "lavfi",
            "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
            "-t", f"{total_duration:.3f}",
            "-c:a", "aac", "-b:a", "192k",
            str(output_path),
        ])
        return output_path

    if len(labels) == 1:
        final_label = labels[0].strip("[]")
        cmd = [
            "ffmpeg", "-v", "error", "-y",
            *inputs,
            "-filter_complex", ";".join(filter_parts),
            "-map", f"[{final_label}]",
            "-t", f"{total_duration:.3f}",
            "-c:a", "aac", "-b:a", "192k",
            str(output_path),
        ]
        run_ffmpeg(cmd)
        return output_path

    amix_inputs = "".join(labels)
    input_count = len(labels)
    filter_parts.append(f"{amix_inputs}amix=inputs={input_count}:duration=longest:dropout_transition=200[mix]")
    filter_complex = ";".join(filter_parts)
    cmd = [
        "ffmpeg", "-v", "error", "-y",
        *inputs,
        "-filter_complex", filter_complex,
        "-map", "[mix]",
        "-t", f"{total_duration:.3f}",
        "-c:a", "aac", "-b:a", "192k",
        str(output_path),
    ]
    run_ffmpeg(cmd)
    return output_path


def _volume_to_db(volume: int) -> str:
    pct = max(0, min(100, int(volume)))
    if pct >= 100:
        return "0dB"
    if pct <= 0:
        return "-100dB"
    db = 20 * (pct / 100) - 0
    if pct < 100:
        db = -40 * (1 - pct / 100)
    return f"{db:.1f}dB"


def normalize_audio(input_path: Path, output_path: Path) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    run_ffmpeg([
        "ffmpeg", "-v", "error", "-y",
        "-i", str(input_path),
        "-af", "loudnorm=I=-16:TP=-1.5:LRA=11",
        "-c:a", "aac", "-b:a", "192k",
        str(output_path),
    ])
    return output_path
