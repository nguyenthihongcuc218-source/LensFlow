from __future__ import annotations

import asyncio
import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

import requests

try:
    import edge_tts
except ImportError:
    edge_tts = None


VOICE_MAP: dict[str, str] = {
    "普通话女声": "zh-CN-XiaoxiaoNeural",
    "普通话男声": "zh-CN-YunxiNeural",
    "自然口播女声": "zh-CN-XiaoyiNeural",
    "温柔女声": "zh-CN-XiaohanNeural",
    "成熟男声": "zh-CN-YunjianNeural",
}

DEFAULT_VOICE = "zh-CN-XiaoxiaoNeural"
PROJECT_ROOT = Path(__file__).resolve().parents[3]
PRONUNCIATION_CONFIG = PROJECT_ROOT / "configs" / "tts_pronunciation.json"


@lru_cache(maxsize=1)
def _pronunciation_replacements() -> dict[str, str]:
    if not PRONUNCIATION_CONFIG.exists():
        return {}
    data = json.loads(PRONUNCIATION_CONFIG.read_text(encoding="utf-8"))
    return {str(key): str(value) for key, value in data.items() if str(key)}


def prepare_tts_text(text: str) -> str:
    """生成仅供语音引擎朗读的文本；字幕和用户原文保持不变。"""
    value = normalize_script_text(text)
    value = re.sub(r"[*_`#]+", "", value)
    for source, spoken in sorted(
        _pronunciation_replacements().items(), key=lambda item: len(item[0]), reverse=True
    ):
        value = value.replace(source, spoken)
    return value


def resolve_voice(name: str) -> str:
    return VOICE_MAP.get(name, DEFAULT_VOICE)


def speed_to_rate(speed: int) -> str:
    delta = int(speed) - 100
    if delta > 0:
        return f"+{delta}%"
    if delta < 0:
        return f"{delta}%"
    return "+0%"


def volume_to_gain(volume: int) -> str:
    pct = max(0, min(100, int(volume)))
    if pct >= 100:
        return "+0dB"
    db = -40 * (1 - pct / 100)
    return f"{db:.1f}dB"


def _synthesize_edge(text: str, output_path: Path, voice: str, rate: str) -> None:
    if edge_tts is None:
        raise RuntimeError("edge-tts 未安装，请运行 pip install edge-tts")
    communicate = edge_tts.Communicate(text, voice, rate=rate)
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(communicate.save(str(output_path)))
    finally:
        loop.close()


def _synthesize_openai(
    text: str, output_path: Path, tts_settings: dict[str, Any], speed: int
) -> None:
    """OpenAI 兼容 TTS（``POST {base_url}/audio/speech``）。

    适配 OpenAI / 火山 / SiliconFlow 等提供 OpenAI 兼容语音接口的服务。
    """
    base_url = str(tts_settings.get("base_url") or "").rstrip("/")
    api_key = tts_settings.get("api_key")
    model = tts_settings.get("model") or "tts-1"
    voice = tts_settings.get("voice") or "alloy"
    if not base_url or not api_key:
        raise RuntimeError("OpenAI 配音未配置 base_url / api_key")
    response = requests.post(
        f"{base_url}/audio/speech",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        json={
            "model": model,
            "voice": voice,
            "input": text,
            "response_format": "mp3",
            "speed": max(0.25, min(4.0, speed / 100)),
        },
        timeout=120,
    )
    response.raise_for_status()
    output_path.write_bytes(response.content)


def generate_segment_tts(
    segments: list[dict[str, Any]],
    work_dir: Path,
    voice_name: str = "普通话女声",
    speed: int = 100,
    tts_settings: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """按分镜逐段生成配音。

    引擎由 ``tts_settings.engine`` 决定（默认 edge）：
    - ``edge``：本地免费，音色由声音设置页的 ``voice_name`` 驱动。
    - ``openai``：OpenAI 兼容语音接口，音色/模型来自配音通道配置。
    """
    tts_settings = tts_settings or {}
    engine = str(tts_settings.get("engine") or "edge").lower()

    voice = resolve_voice(voice_name)
    rate = speed_to_rate(speed)
    work_dir.mkdir(parents=True, exist_ok=True)
    results: list[dict[str, Any]] = []

    for index, segment in enumerate(segments, 1):
        line = str(segment.get("line") or "").strip()
        spoken_line = prepare_tts_text(line)
        audio_path = work_dir / f"tts_{index:03d}.mp3"
        info: dict[str, Any] = {
            "segment_id": segment.get("id"),
            "index": index,
            "path": str(audio_path),
            "line": line,
            "spoken_line": spoken_line,
            "ok": False,
            "error": None,
        }
        if not line:
            info["error"] = "空台词"
            results.append(info)
            continue
        try:
            if engine == "edge":
                _synthesize_edge(spoken_line, audio_path, voice, rate)
            elif engine == "openai":
                _synthesize_openai(spoken_line, audio_path, tts_settings, speed)
            else:
                raise RuntimeError(f"未知配音引擎：{engine}")
            info["ok"] = True
        except Exception as exc:
            info["error"] = str(exc)
        results.append(info)

    return results


def build_continuous_script(segments: list[dict[str, Any]]) -> str:
    """把分镜台词还原成一段连续口播，不在分镜边界插入停顿。"""
    text = "".join(
        str(segment.get("line") or "").strip()
        for segment in segments
        if str(segment.get("line") or "").strip()
    )
    text = re.sub(r"[\r\n\t]+", "", text)
    text = re.sub(r" {2,}", " ", text)
    return text.strip()


def normalize_script_text(text: str) -> str:
    """Preserve authored punctuation while removing layout-only whitespace."""
    text = re.sub(r"[\r\n\t]+", "", str(text or ""))
    text = re.sub(r" {2,}", " ", text)
    return text.strip()


def generate_continuous_tts(
    segments: list[dict[str, Any]],
    work_dir: Path,
    voice_name: str = "普通话女声",
    speed: int = 100,
    tts_settings: dict[str, Any] | None = None,
    script_text: str = "",
) -> dict[str, Any]:
    """一次性生成整段口播，避免逐分镜 MP3 拼接产生气口或重叠。"""
    tts_settings = tts_settings or {}
    engine = str(tts_settings.get("engine") or "edge").lower()
    voice = resolve_voice(voice_name)
    rate = speed_to_rate(speed)
    work_dir.mkdir(parents=True, exist_ok=True)

    # 优先使用用户输入的原始文案。分镜拆句可能丢失句号、问号和感叹号，
    # 重新拼接会改变语义、重音与读音，只能作为旧数据的兜底。
    text = normalize_script_text(script_text) or build_continuous_script(segments)
    spoken_text = prepare_tts_text(text)
    audio_path = work_dir / "tts_continuous.mp3"
    info: dict[str, Any] = {
        "segment_id": None,
        "segment_ids": [segment.get("id") for segment in segments],
        "path": str(audio_path),
        "line": text,
        "spoken_line": spoken_text,
        "ok": False,
        "error": None,
    }
    if not text:
        info["error"] = "空台词"
        return info

    try:
        if engine == "edge":
            _synthesize_edge(spoken_text, audio_path, voice, rate)
        elif engine == "openai":
            _synthesize_openai(spoken_text, audio_path, tts_settings, speed)
        else:
            raise RuntimeError(f"未知配音引擎：{engine}")
        info["ok"] = True
    except Exception as exc:
        info["error"] = str(exc)
    return info


def get_duration_seconds(path: Path) -> float:
    import subprocess
    import json
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_format", "-of", "json", str(path)],
        capture_output=True,
    )
    if result.returncode != 0:
        return 0.0
    data = json.loads(result.stdout.decode("utf-8", errors="ignore"))
    return float(data.get("format", {}).get("duration") or 0)
