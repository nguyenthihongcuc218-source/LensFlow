from __future__ import annotations

import json
from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parents[3]
CONFIG_DIR = PROJECT_ROOT / "configs"
MODEL_CONFIG = CONFIG_DIR / "model_provider.local.json"

# 生产链只保留三个必要引擎：文本 LLM、语音识别和配音。
DEFAULT_TEXT_SETTINGS: dict[str, Any] = {
    "provider": "openai_compatible",
    "base_url": "",
    "api_key": "",
    "model": "",
    "temperature": 0.4,
    "enable_director_analysis": False,
}

DEFAULT_TTS_SETTINGS: dict[str, Any] = {
    "engine": "edge",  # edge（本地免费）| openai（OpenAI 兼容 /audio/speech）
    "voice": "",  # openai 引擎使用，如 alloy/nova；edge 引擎由声音设置页的音色驱动
    "base_url": "",
    "api_key": "",
    "model": "",  # openai 引擎使用，如 tts-1
}

DEFAULT_ASR_SETTINGS: dict[str, Any] = {
    "engine": "whisper",  # whisper（本地 faster-whisper，质量最好+原生时间戳）| funasr | openai（云端）
    # large-v3-turbo：质量接近 large-v3，速度快 4 倍（CPU 跑长视频不卡）
    # 原生返回 segment 级完整时间戳，每句台词对应独立 segment → 每句都能抽到正确帧
    "model": "large-v3-turbo",  # whisper: large-v3-turbo（推荐·快）/ large-v3（最准·慢）；funasr: paraformer-zh；openai: whisper-1
    "language": "zh",
    "base_url": "",
    "api_key": "",
}

_CHANNEL_DEFAULTS: dict[str, dict[str, Any]] = {
    "text": DEFAULT_TEXT_SETTINGS,
    "tts": DEFAULT_TTS_SETTINGS,
    "asr": DEFAULT_ASR_SETTINGS,
}

DEFAULT_MODEL_SETTINGS: dict[str, Any] = {
    name: dict(defaults) for name, defaults in _CHANNEL_DEFAULTS.items()
}

_LLM_KEYS = ("provider", "base_url", "api_key", "model", "temperature")


def _is_legacy(raw: dict[str, Any]) -> bool:
    """旧版扁平结构：顶层直接有 base_url，且没有任何通道键。"""
    return "base_url" in raw and not any(name in raw for name in _CHANNEL_DEFAULTS)


def _migrate_legacy(raw: dict[str, Any]) -> dict[str, Any]:
    """把旧版扁平配置迁移到当前的文本/ASR/TTS 三引擎结构。"""
    shared = {key: raw[key] for key in _LLM_KEYS if key in raw}
    return {
        "text": {**DEFAULT_TEXT_SETTINGS, **shared},
        "tts": dict(DEFAULT_TTS_SETTINGS),
        "asr": dict(DEFAULT_ASR_SETTINGS),
    }


def _merge_channel(name: str, channel_data: Any) -> dict[str, Any]:
    defaults = _CHANNEL_DEFAULTS[name]
    if not isinstance(channel_data, dict):
        return dict(defaults)
    return {**defaults, **channel_data}


def _normalize(raw: dict[str, Any]) -> dict[str, Any]:
    if _is_legacy(raw):
        raw = _migrate_legacy(raw)
    return {name: _merge_channel(name, raw.get(name)) for name in _CHANNEL_DEFAULTS}


def _mask(settings: dict[str, Any]) -> dict[str, Any]:
    masked = json.loads(json.dumps(settings))  # 深拷贝，避免污染原对象
    for channel in masked.values():
        if isinstance(channel, dict) and channel.get("api_key"):
            channel["api_key"] = "********"
    return masked


def load_model_settings(mask_key: bool = False) -> dict[str, Any]:
    if not MODEL_CONFIG.exists():
        settings = _normalize({})
    else:
        settings = _normalize(json.loads(MODEL_CONFIG.read_text(encoding="utf-8")))
    return _mask(settings) if mask_key else settings


def save_model_settings(data: dict[str, Any]) -> dict[str, Any]:
    """按通道增量合并保存。

    - 未出现在 payload 中的通道保留现有配置（支持分通道单独保存）。
    - api_key 为掩码占位符 ``********`` 时，沿用已保存的真实密钥。
    """
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    current = load_model_settings(mask_key=False)
    if _is_legacy(data):
        data = _migrate_legacy(data)

    result: dict[str, Any] = {}
    for name, defaults in _CHANNEL_DEFAULTS.items():
        base = current.get(name) or dict(defaults)
        incoming = data.get(name)
        merged = {**base, **incoming} if isinstance(incoming, dict) else dict(base)
        if merged.get("api_key") == "********":
            merged["api_key"] = base.get("api_key", "")
        result[name] = {**defaults, **merged}

    MODEL_CONFIG.write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return load_model_settings(mask_key=True)


def get_text_settings() -> dict[str, Any]:
    """文本通道：台词生成、分镜拆解。"""
    return load_model_settings(mask_key=False)["text"]


def get_tts_settings() -> dict[str, Any]:
    """配音通道：TTS 引擎与凭据。"""
    return load_model_settings(mask_key=False)["tts"]


def get_asr_settings() -> dict[str, Any]:
    """语音识别通道：成片转写台词。"""
    return load_model_settings(mask_key=False)["asr"]


def get_vision_settings() -> dict[str, Any]:
    """视觉分析由人工/当前 Codex 会话完成，日常生产不调用视觉模型。"""
    return {}


def get_embedding_settings() -> dict[str, Any]:
    """参考话术检索专用的本地中文向量模型。"""
    return {
        "base_url": "http://127.0.0.1:11434/v1",
        "api_key": "local",
        "model": "bge-m3",
    }
