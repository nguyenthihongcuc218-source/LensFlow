from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

import requests


PROJECT_ROOT = Path(__file__).resolve().parents[3]
ASR_DIR = PROJECT_ROOT / "work" / "asr"

# 模型按名称缓存，避免每次请求都重新加载权重。
_FUNASR_CACHE: dict[str, Any] = {}
_WHISPER_CACHE: dict[str, Any] = {}

# 学习场景必用的句级时间戳模型（SenseVoice 不给时间戳，会导致整条视频只产生 1 条映射）
# 本地 whisper 引擎默认用 large-v3：已下载，原生返回 segment 级完整时间戳
# 注：large-v3-turbo 更快但需下载，如已下载可改用 turbo
WHISPER_DEFAULT_MODEL = "large-v3"


def extract_audio(video_path: Path, output_path: Path) -> Path:
    """从视频抽出单声道 16k mp3，体积小且两种引擎都能用。"""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg",
            "-v", "error",
            "-y",
            "-i", str(video_path),
            "-vn",
            "-ac", "1",
            "-ar", "16000",
            "-b:a", "64k",
            str(output_path),
        ],
        capture_output=True,
        check=True,
    )
    return output_path


def _get_funasr(model_name: str):
    try:
        from funasr import AutoModel
    except ImportError:
        raise RuntimeError(
            "未安装 funasr，请运行 pip install funasr，"
            "或在「模型接口 → 语音识别」改用 openai 引擎。"
        )
    if model_name not in _FUNASR_CACHE:
        # 长音频统一配 VAD 切分；Paraformer 再挂标点模型，输出更干净的句子。
        kwargs: dict[str, Any] = {
            "model": model_name,
            "vad_model": "fsmn-vad",
            "disable_update": True,
        }
        if "paraformer" in model_name.lower():
            kwargs["punc_model"] = "ct-punc"
        _FUNASR_CACHE[model_name] = AutoModel(**kwargs)
    return _FUNASR_CACHE[model_name]


def _clean_funasr_text(text: str) -> str:
    """去掉 SenseVoice 的 <|zh|><|EMO|> 等富文本标记。"""
    try:
        from funasr.utils.postprocess_utils import rich_transcription_postprocess
        return rich_transcription_postprocess(text or "").strip()
    except Exception:
        import re
        return re.sub(r"<\|[^|]*\|>", "", text or "").strip()


def _transcribe_funasr(
    audio_path: Path, model_name: str, language: str
) -> list[dict[str, Any]]:
    model_name = model_name or "iic/SenseVoiceSmall"
    model = _get_funasr(model_name)

    gen_kwargs: dict[str, Any] = {
        "input": str(audio_path),
        "batch_size_s": 300,
        "merge_vad": True,
        "merge_length_s": 15,
    }
    if "sensevoice" in model_name.lower():
        gen_kwargs["language"] = language or "auto"
        gen_kwargs["use_itn"] = True

    res = model.generate(**gen_kwargs)
    if not res:
        return []

    item = res[0]
    segments: list[dict[str, Any]] = []
    sentence_info = item.get("sentence_info")
    if sentence_info:
        # Paraformer 带 sentence_info：直接用句级时间戳（毫秒）
        for sent in sentence_info:
            text = _clean_funasr_text(sent.get("text", ""))
            if not text:
                continue
            segments.append(
                {
                    "start": round(float(sent.get("start", 0)) / 1000, 2),
                    "end": round(float(sent.get("end", 0)) / 1000, 2),
                    "text": text,
                }
            )
    elif item.get("timestamp"):
        # Paraformer-zh 返回 token 级 timestamp（无 sentence_info）：
        # 把 timestamp 按顺序对齐到 text 的非标点字符，再按句号切分出句子级时间戳。
        # 这样能让整条视频的每句台词都对应独立的时间区间和画面帧。
        segments = _align_timestamp_to_sentences(item.get("text", ""), item["timestamp"])
    else:
        # SenseVoice：整段干净文本（无任何时间戳）
        text = _clean_funasr_text(item.get("text", ""))
        if text:
            segments.append({"start": 0.0, "end": 0.0, "text": text})
    return segments


def _align_timestamp_to_sentences(
    text: str, timestamps: list[list[int]]
) -> list[dict[str, Any]]:
    """把 funasr 的 token 级 timestamp 对齐到 text 字符，按句号切分出句子级时间戳。

    funasr paraformer-zh 的输出：
    - text: 带标点的完整文本，如 "你好。世界。"
    - timestamp: [[start_ms, end_ms], ...]，按顺序对应 text 中的非标点字符

    本函数：
    1. 给 text 每个非标点字符分配一个 timestamp（标点跳过）
    2. 按句号/问号/感叹号切分 text
    3. 每句取该句首个字符的 start_ms 作为 start，末个字符的 end_ms 作为 end
    """
    text = _clean_funasr_text(text)
    if not text or not timestamps:
        return []

    # 1. 字符 ↔ timestamp 对齐
    # 标点字符集（这些字符不对应 timestamp，因为 punc 模型后加的）
    # 注：字符类里的 ] 需放在开头或转义，[ 不需要转义
    punct_re = re.compile(r"[]，。！？!?…,.;:、\s\"'""''（）()【】[]")
    char_ts: list[list[int] | None] = []
    ts_idx = 0
    for ch in text:
        if punct_re.match(ch):
            char_ts.append(None)
        else:
            if ts_idx < len(timestamps):
                char_ts.append(timestamps[ts_idx])
                ts_idx += 1
            else:
                char_ts.append(None)

    # 2. 按句末标点切分（。！？!?…\n）
    sentence_end_re = re.compile(r"[。！？!?…\n]")
    sentences: list[dict[str, Any]] = []
    cur_start_ms: int | None = None
    cur_end_ms: int | None = None
    cur_text = ""

    for i, ch in enumerate(text):
        if char_ts[i] is not None:
            if cur_start_ms is None:
                cur_start_ms = char_ts[i][0]
            cur_end_ms = char_ts[i][1]
        cur_text += ch
        if sentence_end_re.match(ch):
            if cur_text.strip() and cur_start_ms is not None and cur_end_ms is not None:
                sentences.append({
                    "start": round(cur_start_ms / 1000, 2),
                    "end": round(cur_end_ms / 1000, 2),
                    "text": cur_text.strip(),
                })
            cur_text = ""
            cur_start_ms = None
            cur_end_ms = None

    # 3. 处理末尾没有句号的情况
    if cur_text.strip() and cur_start_ms is not None and cur_end_ms is not None:
        sentences.append({
            "start": round(cur_start_ms / 1000, 2),
            "end": round(cur_end_ms / 1000, 2),
            "text": cur_text.strip(),
        })

    # 4. 兜底：对齐失败（ts 数量不匹配导致全 None）→ 退化为单段
    if not sentences and text:
        return [{"start": 0.0, "end": 0.0, "text": text}]

    return sentences


# 信息流短视频单镜头通常 2-4 秒，超过此值的长段会被强制再切
MAX_SEGMENT_SECONDS = 5.0


def _split_long_segment(seg: dict[str, Any], max_sec: float = MAX_SEGMENT_SECONDS) -> list[dict[str, Any]]:
    """把一个超过 max_sec 的 ASR 段按标点切成更短的子段，时间按字数比例分配。

    信息流视频画面切换快，单段 11 秒的画面在学习时抽帧跨度太大、标签不准，
    渲染时也过长。按逗号/分号等次级标点再切，每段控制在 max_sec 以内。
    """
    text = (seg.get("text") or "").strip()
    start = float(seg.get("start") or 0)
    end = float(seg.get("end") or start)
    duration = end - start
    if not text or duration <= max_sec:
        return [seg]

    # 按次级标点切（逗号、分号、顿号、空格），保留分隔符后
    parts = re.split(r"(?<=[，,；;、\s])", text)
    parts = [p for p in (p.strip() for p in parts) if p]
    if len(parts) <= 1:
        # 无标点可切：按字数硬切
        chars_per_sec = len(text) / duration if duration > 0 else 1
        max_chars = max(4, int(max_sec * chars_per_sec))
        parts = [text[i:i + max_chars] for i in range(0, len(text), max_chars)]

    # 按字数比例分配时间
    total_chars = sum(len(p) for p in parts)
    if total_chars == 0:
        return [seg]

    result: list[dict[str, Any]] = []
    cur = start
    for p in parts:
        frac = len(p) / total_chars
        seg_dur = duration * frac
        seg_end = min(cur + seg_dur, end)
        result.append({"start": round(cur, 2), "end": round(seg_end, 2), "text": p})
        cur = seg_end
    # 确保最后一段对齐到 end
    if result:
        result[-1]["end"] = round(end, 2)
    return result


def _split_long_segments(segments: list[dict[str, Any]], max_sec: float = MAX_SEGMENT_SECONDS) -> list[dict[str, Any]]:
    """对整条 segments 列表做长段切分后处理。"""
    out: list[dict[str, Any]] = []
    for seg in segments:
        out.extend(_split_long_segment(seg, max_sec))
    return out


def _merge_short_segments(
    segments: list[dict[str, Any]], min_chars: int = 10
) -> list[dict[str, Any]]:
    """合并过短的 ASR 段，避免台词在 textarea 里显示为竖排一行一短句。

    whisper 等引擎有时按自然停顿切段，每段只有 2-5 个字，
    用 \\n 拼接后在台词框里看起来像竖排。合并策略：
    - 当前段文本 < min_chars 且无句末标点 → 合并到下一段
    - 合并后时间区间取 [首段.start, 末段.end]
    """
    if not segments:
        return []
    sentence_end = re.compile(r"[。！？!?…\n]")
    merged: list[dict[str, Any]] = []
    buf_text = ""
    buf_start: float | None = None
    buf_end: float = 0.0

    for seg in segments:
        text = (seg.get("text") or "").strip()
        start = float(seg.get("start") or 0)
        end = float(seg.get("end") or start)
        if buf_start is None:
            buf_start = start
        buf_end = end
        buf_text += text

        # 句末标点或已累积足够字数 → 收束
        if sentence_end.search(text) or len(buf_text) >= min_chars:
            merged.append({"start": round(buf_start, 2), "end": round(buf_end, 2), "text": buf_text.strip()})
            buf_text = ""
            buf_start = None

    # 末尾残余
    if buf_text.strip() and buf_start is not None:
        merged.append({"start": round(buf_start, 2), "end": round(buf_end, 2), "text": buf_text.strip()})
    elif buf_text.strip() and merged:
        # 极端情况：残余文本拼到最后一段
        merged[-1]["text"] += buf_text.strip()

    return merged if merged else segments


def _split_text_to_sentences(text: str) -> list[str]:
    """按中文标点和换行切句，过滤空串。用于无时间戳时的兜底切分。"""
    if not text:
        return []
    # 按句号/问号/感叹号/换行切，保留分隔符
    parts = re.split(r"(?<=[。！？!?…\n])", text)
    sentences = []
    for p in parts:
        p = p.strip()
        # 长句再按逗号断开，避免一句过长
        if len(p) > 40:
            sub = re.split(r"[，,；;]", p)
            sentences.extend(s.strip() for s in sub if s.strip())
        elif p:
            sentences.append(p)
    return sentences


def _fallback_split_segments(
    full_text: str, audio_path: Path, language: str
) -> list[dict[str, Any]]:
    """当 ASR 只返回整段无时间戳文本时的兜底策略：

    1. 优先用 paraformer-zh 重新转写（带句级时间戳，最准）
    2. 若仍失败（如模型未安装），按句号切分整段文本，
       配合音频总时长均匀分配时间戳（不精确但能保证每句都有帧可抽）
    """
    # 策略 1：用 paraformer-zh 重转
    try:
        sentences = _transcribe_funasr(audio_path, SENTENCE_LEVEL_MODEL, language)
        # 检查是否真的拿到了句级时间戳（多于 1 条且时间非全 0）
        if len(sentences) >= 2 or (
            sentences and sentences[0].get("end", 0) > sentences[0].get("start", 0)
        ):
            return sentences
    except Exception:
        pass

    # 策略 2：按标点切分 + 均分时长
    sents = _split_text_to_sentences(full_text)
    if not sents:
        return [{"start": 0.0, "end": 0.0, "text": full_text}]

    # 取音频时长作为总长，均分给每句
    total = _get_audio_duration(audio_path)
    if total <= 0:
        total = max(5.0, len(sents) * 3.0)  # 兜底假设

    per = total / len(sents)
    segments: list[dict[str, Any]] = []
    for i, s in enumerate(sents):
        start = round(i * per, 2)
        end = round((i + 1) * per, 2)
        segments.append({"start": start, "end": end, "text": s})
    return segments


def _get_audio_duration(audio_path: Path) -> float:
    """读取音频时长（秒）。"""
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-show_entries", "format=duration",
                "-of", "json", str(audio_path),
            ],
            capture_output=True, text=True, encoding="utf-8", errors="ignore",
        )
        import json
        return float(json.loads(result.stdout)["format"]["duration"])
    except Exception:
        return 0.0


def _transcribe_openai(
    audio_path: Path, asr_settings: dict[str, Any], language: str
) -> list[dict[str, Any]]:
    base_url = str(asr_settings.get("base_url") or "").rstrip("/")
    api_key = asr_settings.get("api_key")
    model = asr_settings.get("model") or "whisper-1"
    if not base_url or not api_key:
        raise RuntimeError("openai 转写未配置 base_url / api_key")

    data: dict[str, Any] = {"model": model, "response_format": "verbose_json"}
    if language:
        data["language"] = language
    with open(audio_path, "rb") as fh:
        response = requests.post(
            f"{base_url}/audio/transcriptions",
            headers={"Authorization": f"Bearer {api_key}"},
            files={"file": (audio_path.name, fh, "audio/mpeg")},
            data=data,
            timeout=600,
        )
    response.raise_for_status()
    payload = response.json()
    segs = payload.get("segments") or []
    result = [
        {
            "start": round(float(s.get("start", 0)), 2),
            "end": round(float(s.get("end", 0)), 2),
            "text": (s.get("text") or "").strip(),
        }
        for s in segs
        if (s.get("text") or "").strip()
    ]
    if not result and payload.get("text"):
        result = [{"start": 0.0, "end": 0.0, "text": str(payload["text"]).strip()}]
    return result


def _get_whisper_model(model_name: str):
    """按名称缓存加载 faster-whisper 模型。优先 GPU + float16（4x 提速），失败回退 CPU。"""
    if model_name in _WHISPER_CACHE:
        return _WHISPER_CACHE[model_name]
    from faster_whisper import WhisperModel
    import ctranslate2

    # 优先 GPU：RTX 3060 实测 41s 音频 CPU 要 42s，GPU 只要 10s（4x 提速）
    # compute_type=float16：GPU 上比 int8 快 2 倍且准确度几乎无损
    cuda_count = ctranslate2.get_cuda_device_count()
    if cuda_count > 0:
        try:
            model = WhisperModel(model_name, device="cuda", compute_type="float16")
            _WHISPER_CACHE[model_name] = model
            print(f"[whisper] 已加载 {model_name} 到 GPU（cuda, float16）")
            return model
        except Exception as e:
            print(f"[whisper] GPU 加载失败，回退 CPU：{e}")

    # 回退 CPU：compute_type=int8（CPU 上 int8 最快）
    model = WhisperModel(model_name, device="cpu", compute_type="int8")
    _WHISPER_CACHE[model_name] = model
    print(f"[whisper] 已加载 {model_name} 到 CPU（cpu, int8）")
    return model


def _transcribe_whisper_local(
    audio_path: Path, model_name: str, language: str
) -> list[dict[str, Any]]:
    """本地 faster-whisper 转写。

    原生返回 segment 级时间戳（每句一个 segment，带 start/end），
    不需要像 paraformer-zh 那样做 token 对齐。

    质量参数：
    - beam_size=8：比默认 5 更准（用户要求识别质量最好）
    - vad_filter=True：过滤静音段，提升识别准确度
    - condition_on_previous_text=True：利用上下文纠错
    """
    model_name = model_name or WHISPER_DEFAULT_MODEL
    model = _get_whisper_model(model_name)

    # language=None 表示自动检测；指定 "zh" 提升中文准确度
    lang = language if language and language != "auto" else None

    segments_gen, info = model.transcribe(
        str(audio_path),
        language=lang,
        beam_size=8,
        vad_filter=True,
        condition_on_previous_text=True,
    )

    segments: list[dict[str, Any]] = []
    for seg in segments_gen:
        text = (seg.text or "").strip()
        if not text:
            continue
        segments.append(
            {
                "start": round(float(seg.start), 2),
                "end": round(float(seg.end), 2),
                "text": text,
            }
        )
    return segments


def transcribe_video(video_path: str, asr_settings: dict[str, Any]) -> dict[str, Any]:
    """成片 → 台词。返回带时间戳的分句 + 拼接好的脚本文本。"""
    video = Path(video_path)
    if not video.exists():
        raise FileNotFoundError(f"视频不存在：{video_path}")

    audio_path = ASR_DIR / f"{video.stem}.mp3"
    extract_audio(video, audio_path)

    engine = str(asr_settings.get("engine") or "funasr").lower()
    language = str(asr_settings.get("language") or "zh")

    if engine == "funasr":
        segments = _transcribe_funasr(audio_path, asr_settings.get("model"), language)
    elif engine == "whisper":
        # 本地 faster-whisper：原生 segment 级时间戳，识别质量最好
        segments = _transcribe_whisper_local(audio_path, asr_settings.get("model"), language)
    elif engine == "openai":
        segments = _transcribe_openai(audio_path, asr_settings, language)
    else:
        raise RuntimeError(f"未知语音识别引擎：{engine}")

    # 检测退化情况：只有 1 条且无时间戳（start=end=0）
    # 这通常是 SenseVoice 等无时间戳模型的输出，会导致整条视频只产生 1 条映射
    # 且永远抽开头第一帧打标 → 画面分类全部基于开头，失去学习意义
    used_fallback = False
    if len(segments) <= 1 and segments and segments[0].get("start", 0) == 0 and segments[0].get("end", 0) == 0:
        full_text = segments[0].get("text", "") if segments else ""
        if full_text:
            fallback_segments = _fallback_split_segments(full_text, audio_path, language)
            if len(fallback_segments) > 1:
                segments = fallback_segments
                used_fallback = True

    # 长段强制切分：信息流视频单镜头不超过 5 秒，
    # ASR 按自然停顿切的段可能长达 11 秒，按标点再切成短段
    segments = _split_long_segments(segments)

    # 短段合并：whisper 有时按停顿切成 2-3 字的碎片段，
    # 用 \n 拼接后 textarea 里看起来像竖排。合并到每段 ≥10 字再拼。
    segments = _merge_short_segments(segments)

    lines = [seg["text"] for seg in segments]
    return {
        "engine": engine,
        "language": language,
        "duration": segments[-1]["end"] if segments else 0.0,
        "segment_count": len(segments),
        "segments": segments,
        "text": "\n".join(lines),  # 每句一行，便于在台词框里编辑
        "plain": "".join(lines),  # 连续文本
        "used_fallback": used_fallback,  # 标记是否触发了兜底切分
    }
