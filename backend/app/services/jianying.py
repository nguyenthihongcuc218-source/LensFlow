from __future__ import annotations

import json
import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from . import storage


PROJECT_ROOT = Path(__file__).resolve().parents[3]
OUTPUT_DIR = PROJECT_ROOT / "outputs"

SCALE_MAP = {30: 10000000, 60: 10000000}
MICRO_PER_SEC = 10000000


def _now_ms() -> int:
    return int(datetime.now().timestamp() * 1000)


def _microseconds(seconds: float) -> int:
    return int(round(seconds * MICRO_PER_SEC))


def _build_material(material: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "video",
        "id": str(uuid.uuid4()),
        "md5": "",
        "path": str(material.get("path", "")),
        "duration": _microseconds(float(material.get("duration") or 0)),
        "width": int(material.get("width") or 1080),
        "height": int(material.get("height") or 1920),
        "fps": float(material.get("fps") or 30.0),
        "local_id": "",
        "local_material_id": "",
        "material_name": str(material.get("filename", "")),
        "is_ai_generate_tone": False,
        "is_copyright": False,
        "is_text_edit_overdub": False,
        "extra_material_refs": [],
    }


def export_draft(
    storyboard: dict[str, Any],
    width: int = 1080,
    height: int = 1920,
    fps: int = 30,
) -> dict[str, Any]:
    segments = storyboard.get("segments", [])
    if not segments:
        raise RuntimeError("分镜为空，无法导出草稿")

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    raw_name = storyboard.get("title", "untitled")
    draft_name = re.sub(r"[\\/:*?\"<>|]+", "_", raw_name).strip() or "untitled"
    draft_dir = OUTPUT_DIR / f"{draft_name}_jianying"
    draft_dir.mkdir(parents=True, exist_ok=True)

    scale = SCALE_MAP.get(fps, 10000000)
    canvas_config = {
        "width": width,
        "height": height,
        "scale": scale,
        "fps": fps,
    }

    materials_list: list[dict[str, Any]] = []
    videos: list[dict[str, Any]] = []
    audios: list[dict[str, Any]] = []
    texts: list[dict[str, Any]] = []

    cursor_us = 0
    for index, segment in enumerate(segments, 1):
        material_id = segment.get("selected_material_id")
        if not material_id:
            continue
        material = storage.get_material(int(material_id))
        if not material:
            continue

        mat_obj = _build_material(material)
        materials_list.append(mat_obj)

        duration = float(segment.get("duration") or 2.0)
        duration_us = _microseconds(duration)
        source_duration = _microseconds(float(material.get("duration") or duration))

        video_segment = {
            "id": str(uuid.uuid4()),
            "type": "video",
            "material_id": mat_obj["id"],
            "source": 0,
            "target": cursor_us,
            "source_duration": source_duration,
            "target_duration": duration_us,
            "scale": 1.0,
            "crop": {"left": 0, "top": 0, "right": 0, "bottom": 0},
            "extra_material_refs": [],
            "common_keyframes": [],
            "render_index": index,
        }
        videos.append(video_segment)

        line = str(segment.get("line") or "")
        if line:
            text_segment = {
                "id": str(uuid.uuid4()),
                "type": "text",
                "text": line,
                "start": cursor_us,
                "end": cursor_us + duration_us,
                "font": {"name": "Microsoft YaHei", "size": 58, "color": "#FFFFFF", "bold": True},
                "position": {"x": 0.5, "y": 0.85},
                "outline": {"color": "#000000", "width": 4},
                "background": None,
                "render_index": index + 1000,
            }
            texts.append(text_segment)

        cursor_us += duration_us

    draft_content = {
        "version": "1.0",
        "canvas": canvas_config,
        "materials": materials_list,
        "tracks": [
            {"type": "video", "segments": videos},
            {"type": "text", "segments": texts},
            {"type": "audio", "segments": audios},
        ],
        "duration": cursor_us,
        "fps": fps,
        "scale": scale,
    }

    draft_path = draft_dir / "draft_content.json"
    draft_path.write_text(
        json.dumps(draft_content, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    meta_path = draft_dir / "draft_meta_info.json"
    meta = {
        "draft_name": draft_name,
        "draft_id": str(uuid.uuid4()),
        "draft_folder": str(draft_dir),
        "duration": cursor_us,
        "create_time": _now_ms(),
        "platform": "jianying",
    }
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    return {
        "draft_dir": str(draft_dir),
        "draft_name": draft_name,
        "segments": len(videos),
        "texts": len(texts),
        "message": f"草稿已导出到 {draft_dir}，可导入剪映/CapCut",
    }
