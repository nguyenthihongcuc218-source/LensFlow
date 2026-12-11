from __future__ import annotations

import base64
import json
import math
import re
import subprocess
from pathlib import Path
from typing import Any

from . import llm


PROJECT_ROOT = Path(__file__).resolve().parents[3]
FRAMES_DIR = PROJECT_ROOT / "work" / "frames"
VISION_CACHE = PROJECT_ROOT / "work" / "vision_cache.json"


def _assert_local_output(path: Path) -> None:
    """【铁规则防护】所有产出文件必须写入本机硬盘，禁止写入共享盘。

    共享盘（UNC 路径 \\\\* 或映射盘符如 Z:）对所有文件只读，
    标签、抽帧图片、缩略图、缓存等产出只能放在 PROJECT_ROOT/work 下。
    """
    p = path.resolve()
    try:
        p.relative_to(PROJECT_ROOT.resolve())
    except ValueError:
        # 不在项目目录下，检查是否是共享盘路径
        s = str(p)
        if s.startswith("\\\\") or (len(s) >= 2 and s[1] == ":" and s[0].upper() not in ("C", "D")):
            raise PermissionError(f"【铁规则】禁止写入共享盘路径：{s}，所有产出只能放在本地 {PROJECT_ROOT}")



def extract_frames(
    video_path: Path,
    output_dir: Path,
    interval: int = 3,
    max_frames: int = 6,
    downscale: int = 512,
    duration: float = 0.0,
) -> list[Path]:
    """均匀抽帧，并降分辨率（长边 ≤ downscale）以压低视觉 token。"""
    _assert_local_output(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    for stale in output_dir.glob("frame_*.jpg"):
        stale.unlink()
    # 长视频不能只看开头。超过默认采样窗口时，均匀覆盖完整时间轴。
    if duration > interval * max_frames:
        for index in range(max_frames):
            timestamp = duration * (index + 0.5) / max_frames
            output = output_dir / f"frame_{index + 1:03d}.jpg"
            subprocess.run(
                [
                    "ffmpeg", "-v", "error", "-y", "-ss", f"{timestamp:.3f}",
                    "-i", str(video_path), "-frames:v", "1",
                    "-vf", f"scale={downscale}:{downscale}:force_original_aspect_ratio=decrease",
                    "-q:v", "3", str(output),
                ],
                capture_output=True,
            )
        return sorted(output_dir.glob("frame_*.jpg"))

    vf = f"fps=1/{interval},scale={downscale}:{downscale}:force_original_aspect_ratio=decrease"
    subprocess.run(
        [
            "ffmpeg", "-v", "error",
            "-i", str(video_path),
            "-vf", vf,
            "-frames:v", str(max_frames),
            "-q:v", "3",
            str(output_dir / "frame_%03d.jpg"),
        ],
        capture_output=True,
    )
    return sorted(output_dir.glob("frame_*.jpg"))


def grab_frame(video_path: Path, t: float, output_path: Path, downscale: int = 720) -> Path | None:
    """抓取视频在第 t 秒的一帧（用于字幕预览背景）。"""
    _assert_local_output(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-y",
            "-ss", f"{max(0.0, t):.2f}", "-i", str(video_path),
            "-frames:v", "1",
            "-vf", f"scale={downscale}:{downscale}:force_original_aspect_ratio=decrease",
            "-q:v", "3",
            str(output_path),
        ],
        capture_output=True,
    )
    return output_path if output_path.exists() else None


def build_montage(frames: list[Path], output_path: Path) -> Path | None:
    _assert_local_output(output_path)
    """把多帧拼成一张宫格图：N 张图 → 1 张，视觉调用按 1 张图计费。"""
    n = len(frames)
    if n <= 1:
        return frames[0] if frames else None
    cols = math.ceil(math.sqrt(n))
    rows = math.ceil(n / cols)
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-y",
            "-framerate", "1",
            "-i", str(frames[0].parent / "frame_%03d.jpg"),
            "-frames:v", "1",
            "-vf", f"tile={cols}x{rows}",
            "-q:v", "3",
            str(output_path),
        ],
        capture_output=True,
    )
    return output_path if output_path.exists() else None


def encode_frame_base64(path: Path) -> str:
    data = path.read_bytes()
    return base64.b64encode(data).decode("ascii")


def _file_signature(path: Path) -> str:
    st = path.stat()
    return f"{st.st_size}:{int(st.st_mtime)}"


def _load_cache() -> dict[str, str]:
    try:
        return json.loads(VISION_CACHE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_cache(cache: dict[str, str]) -> None:
    _assert_local_output(VISION_CACHE)
    VISION_CACHE.parent.mkdir(parents=True, exist_ok=True)
    VISION_CACHE.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")


def parse_vision_tags(content: str) -> list[str]:
    fenced = re.search(r"```(?:json)?\s*(.*?)\s*```", content, flags=re.S)
    if fenced:
        text = fenced.group(1)
    else:
        start = content.find("{")
        if start >= 0:
            end = content.rfind("}")
            text = content[start : end + 1]
        else:
            text = content

    try:
        data = json.loads(text)
        if isinstance(data, dict):
            tags = data.get("tags") or data.get("labels") or data.get("visual_tags")
            if isinstance(tags, list):
                return [str(t).strip() for t in tags if str(t).strip()]
            if isinstance(tags, str):
                return [t.strip() for t in tags.split("、，,") if t.strip()]
    except (json.JSONDecodeError, ValueError):
        pass

    parts = re.split(r"[、，,\n]", content)
    tags = [p.strip().strip('"\'').strip("[]") for p in parts if p.strip() and len(p.strip()) < 20]
    return tags[:8]


def parse_vision_desc(content: str) -> str:
    """从视觉模型的 JSON 响应中提取画面描述句（desc 字段）。"""
    fenced = re.search(r"```(?:json)?\s*(.*?)\s*```", content, flags=re.S)
    if fenced:
        text = fenced.group(1)
    else:
        start = content.find("{")
        if start >= 0:
            end = content.rfind("}")
            text = content[start : end + 1]
        else:
            text = content
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            desc = data.get("desc") or data.get("description") or ""
            if isinstance(desc, str):
                return desc.strip()
    except (json.JSONDecodeError, ValueError):
        pass
    return ""


def parse_vision_data(content: str) -> dict[str, Any]:
    """解析模型无关的统一视觉结构；无效响应返回空字典。"""
    fenced = re.search(r"```(?:json)?\s*(.*?)\s*```", content, flags=re.S | re.I)
    text = fenced.group(1) if fenced else content
    start, end = text.find("{"), text.rfind("}")
    if start >= 0 and end > start:
        text = text[start:end + 1]
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    result: dict[str, Any] = {}
    for key in ("desc", "scene", "shot_type"):
        if data.get(key):
            result[key] = str(data[key]).strip()
    for key in ("tags", "objects", "actions", "selling_points", "avoid"):
        value = data.get(key)
        if isinstance(value, list):
            result[key] = list(dict.fromkeys(str(item).strip() for item in value if str(item).strip()))
    try:
        result["confidence"] = max(0.0, min(1.0, float(data.get("confidence", 0))))
    except (TypeError, ValueError):
        result["confidence"] = 0.0
    return result


def tag_single_material(
    material: dict[str, Any],
    model_settings: dict[str, Any],
    frame_interval: int = 3,
    max_frames: int = 6,
    downscale: int = 512,
    use_montage: bool = True,
    cache: dict[str, str] | None = None,
    force: bool = False,
) -> dict[str, Any]:
    material_id = int(material["id"])
    filename = material.get("filename", "")
    video_path = Path(material["path"])
    if not video_path.exists():
        return {"material_id": material_id, "filename": filename, "new_tags": [], "error": "文件不存在"}

    # 文件签名缓存：内容未变且已打过标，直接跳过（不抽帧、不调用模型，零花费）
    signature = _file_signature(video_path)
    if cache is not None and not force and cache.get(str(video_path)) == signature:
        return {"material_id": material_id, "filename": filename, "new_tags": [], "cached": True}

    if not llm.is_configured(model_settings):
        return {"material_id": material_id, "filename": filename, "new_tags": [], "error": "视觉模型未配置"}

    frame_dir = FRAMES_DIR / f"mat_{material_id}"
    frames = extract_frames(
        video_path, frame_dir, interval=frame_interval, max_frames=max_frames,
        downscale=downscale, duration=float(material.get("duration") or 0),
    )
    if not frames:
        return {"material_id": material_id, "filename": filename, "new_tags": [], "error": "抽帧失败"}

    # 拼图：多帧合成一张宫格图 → 视觉调用只传 1 张图
    if use_montage and len(frames) > 1:
        montage = build_montage(frames, frame_dir / "montage.jpg")
        images = [montage] if montage else frames
    else:
        images = frames

    existing_tags = material.get("tags", [])
    prompt = (
        "你是视频画面分析专家。请仔细分析这些视频截图（可能是多帧拼成的宫格图，按时间从左到右、从上到下排列），"
        "纯根据【画面内容】为这个视频素材生成画面描述和检索标签。\n\n"
        "要求：\n"
        '- desc: 一句话描述画面实际看到的内容（如"手持清牙器在牙齿模型上演示清洁效果"），20-40字\n'
        "- tags: 3-8个短标签，每个2-6字，描述画面主体/动作/场景\n"
        "- objects: 画面中的产品、人物、牙模、按钮、包装等主体\n"
        "- actions: 冲洗、按按钮、充电、开箱、手持展示等真实动作\n"
        "- scene: 场景；shot_type: 景别；selling_points: 能被画面证明的卖点\n"
        "- avoid: 明显不适合该镜头表达的用途；confidence: 0到1置信度\n"
        "- 只根据画面实际看到的内容，不要臆想\n"
        "- 标签要具体可检索（如'清牙器特写''牙齿清洁''手持展示'），避免'视频''画面'等无意义标签\n\n"
        f"该素材的文件夹路径是：{material.get('folder','')}/{filename}\n"
        "输出JSON：{\"desc\":\"画面描述\",\"tags\":[],\"objects\":[],\"actions\":[],"
        "\"scene\":\"\",\"shot_type\":\"\",\"selling_points\":[],\"avoid\":[],\"confidence\":0.0}。只输出JSON。"
    )

    content_parts: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
    for image in images:
        b64 = encode_frame_base64(image)
        content_parts.append({
            "type": "image_url",
            "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
        })

    # 重试逻辑：免费模型可能返回 429
    import time as _time
    max_retries = 4
    for attempt in range(max_retries):
        try:
            result_content = llm.chat(
                model_settings,
                [{"role": "user", "content": content_parts}],
                temperature=0.3,
                max_tokens=512,
                timeout=60,
            )
            break
        except Exception as exc:
            err_str = str(exc)
            if "429" in err_str and attempt < max_retries - 1:
                wait = 10 * (attempt + 1)
                _time.sleep(wait)
                continue
            return {"material_id": material_id, "filename": filename, "new_tags": [], "error": str(exc)}

    new_tags = parse_vision_tags(result_content)
    desc = parse_vision_desc(result_content)
    vision_data = parse_vision_data(result_content)
    existing_set = {t.lower() for t in existing_tags}
    filtered = [t for t in new_tags if t.lower() not in existing_set]
    if cache is not None:
        cache[str(video_path)] = signature
    return {
        "material_id": material_id,
        "filename": filename,
        "new_tags": filtered,
        "desc": desc,
        "vision_data": vision_data,
        "frame_count": len(frames),
        "images_sent": len(images),
        "raw_response": result_content[:200],
    }

def tag_materials(
    materials: list[dict[str, Any]],
    model_settings: dict[str, Any],
    frame_interval: int = 3,
    max_frames: int = 6,
    downscale: int = 512,
    use_montage: bool = True,
    use_cache: bool = True,
    force: bool = False,
) -> list[dict[str, Any]]:
    cache = _load_cache() if use_cache else None
    results: list[dict[str, Any]] = []
    for material in materials:
        results.append(
            tag_single_material(
                material=material,
                model_settings=model_settings,
                frame_interval=frame_interval,
                max_frames=max_frames,
                downscale=downscale,
                use_montage=use_montage,
                cache=cache,
                force=force,
            )
        )
    if cache is not None:
        _save_cache(cache)
    return results
