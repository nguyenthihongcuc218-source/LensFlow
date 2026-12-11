"""整段台词编导分析：先理解全文再输出分句与素材意图。"""
from __future__ import annotations

import json
import re
from typing import Any

from . import llm, script_modules
from .storyboard import extract_line_requirement_items, normalize_semantic_lines


VALID_MODULE_IDS = {str(module["id"]) for module in script_modules.modules()}


def _folder_hints_from_prefix(prefix: str) -> str:
    normalized = str(prefix or "").replace("\\", "/").strip("/")
    if "/" in normalized:
        return normalized.split("/")[-1]
    return normalized


def _module_catalog() -> str:
    lines: list[str] = []
    for module in script_modules.modules():
        folders = [
            _folder_hints_from_prefix(prefix)
            for prefix in module.get("material_prefixes") or []
        ]
        unique_folders = list(dict.fromkeys(folder for folder in folders if folder))
        lines.append(
            f"- {module['id']}｜{module['name']}｜{module.get('description', '')}\n"
            f"  可选素材目录：{'、'.join(unique_folders)}"
        )
    return "\n".join(lines)


def _parse_director_response(content: str) -> dict[str, Any]:
    fenced = re.search(r"```(?:json)?\s*(.*?)\s*```", content, flags=re.S | re.I)
    text = fenced.group(1) if fenced else content
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return {}
    try:
        data = json.loads(text[start : end + 1])
    except (ValueError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _normalize_script_text(text: str) -> str:
    return re.sub(r"[\s，,。！？!?；;：:、\"'""''（）()【】\\[\\]]+", "", str(text or ""))


def _allowed_folders_for_module(module_id: str) -> list[str]:
    module = script_modules.module_by_id(module_id)
    if not module:
        return []
    folders = [
        _folder_hints_from_prefix(prefix)
        for prefix in module.get("material_prefixes") or []
    ]
    return list(dict.fromkeys(folder for folder in folders if folder))


def _sanitize_folder_list(
    values: Any,
    *,
    module_id: str,
    allowed: list[str] | None = None,
) -> list[str]:
    if not isinstance(values, list):
        return []
    allowed = allowed or _allowed_folders_for_module(module_id)
    allowed_map = {folder.casefold(): folder for folder in allowed}
    result: list[str] = []
    for value in values:
        folder = str(value or "").strip()
        if not folder:
            continue
        if folder in allowed:
            result.append(folder)
            continue
        tail = folder.split("/")[-1]
        if tail in allowed:
            result.append(tail)
            continue
        matched = allowed_map.get(folder.casefold()) or allowed_map.get(tail.casefold())
        if matched:
            result.append(matched)
    return list(dict.fromkeys(result))


def _merge_plan_segments(plan: list[dict[str, Any]]) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    for item in plan:
        if not merged:
            merged.append(dict(item))
            continue
        if merged[-1].pop("_merge_next", False):
            previous = merged[-1]
            previous["line"] = str(previous.get("line") or "") + str(item.get("line") or "")
            for key in ("preferred_folders", "avoid_folders", "required_tags", "preferred_tags", "avoid_tags"):
                previous[key] = list(
                    dict.fromkeys(
                        list(previous.get(key) or []) + list(item.get(key) or [])
                    )
                )
            previous["intent"] = str(previous.get("intent") or item.get("intent") or "")
            previous["_merge_next"] = bool(item.get("must_merge_with_next"))
            continue
        current = dict(item)
        current["_merge_next"] = bool(item.get("must_merge_with_next"))
        merged.append(current)
    for item in merged:
        item.pop("_merge_next", None)
    return merged


def _normalize_plan_items(
    raw_plan: list[Any],
    *,
    script_text: str,
) -> list[dict[str, Any]]:
    cleaned: list[dict[str, Any]] = []
    for item in raw_plan:
        if not isinstance(item, dict):
            continue
        line = str(item.get("line") or item.get("text") or "").strip()
        if not line:
            continue
        module_id = str(item.get("module_id") or "").upper()
        if module_id not in VALID_MODULE_IDS:
            module_id = ""
        cleaned.append({
            "line": line,
            "module_id": module_id,
            "intent": str(item.get("intent") or "").strip(),
            "preferred_folders": item.get("preferred_folders") or [],
            "avoid_folders": item.get("avoid_folders") or [],
            "visual_query": str(item.get("visual_query") or "").strip(),
            "required_tags": item.get("required_tags") or [],
            "preferred_tags": item.get("preferred_tags") or [],
            "avoid_tags": item.get("avoid_tags") or [],
            "shot_type": str(item.get("shot_type") or "").strip(),
            "emotion": str(item.get("emotion") or "").strip(),
            "duration_hint_sec": item.get("duration_hint_sec"),
            "adjacent_difficulty": str(item.get("adjacent_difficulty") or "normal").strip().lower(),
            "must_merge_with_next": bool(item.get("must_merge_with_next")),
        })
    if not cleaned:
        return []

    cleaned = _merge_plan_segments(cleaned)
    lines = normalize_semantic_lines([str(item.get("line") or "") for item in cleaned])
    if len(lines) != len(cleaned):
        return [{"line": line} for line in lines]

    normalized_script = _normalize_script_text(script_text)
    joined = _normalize_script_text("".join(lines))
    if normalized_script and joined and joined not in normalized_script and normalized_script not in joined:
        overlap = sum(1 for ch in joined if ch in normalized_script)
        if overlap / max(len(joined), 1) < 0.7:
            return []

    result: list[dict[str, Any]] = []
    for item, line in zip(cleaned, lines):
        module_id = str(item.get("module_id") or "").upper()
        allowed = _allowed_folders_for_module(module_id) if module_id else []
        preferred = _sanitize_folder_list(item.get("preferred_folders"), module_id=module_id, allowed=allowed)
        avoid = _sanitize_folder_list(item.get("avoid_folders"), module_id=module_id, allowed=allowed)
        result.append({
            **item,
            "line": line,
            "module_id": module_id,
            "preferred_folders": preferred,
            "avoid_folders": avoid,
        })
    return result


def build_director_prompt(
    *,
    title: str,
    script_text: str,
    duration: int,
    structure_template: str,
    platform: str,
) -> str:
    return f"""你是短视频带货编导。请先通读整段台词，理解叙事节奏与每个镜头的画面证据，再输出分句计划。

产品：{title}
平台：{platform}
结构：{structure_template}
目标时长：{duration}秒

六模块素材目录（preferred_folders 只能从中选择，且必须属于对应 module_id）：
{_module_catalog()}

分句规则：
- 只分句，不改写、不增删卖点、不改产品名。
- 每个中文逗号“，”或英文逗号“,”后都必须分句；句号、问号、感叹号和分号也分句。
- 顿号“、”不能分句。
- 禁止把“认准正品不踩坑”切成“认准正品不踩”/“坑。”。
- 同一句混有两个不同画面意图时才拆开；若必须拆，用 must_merge_with_next=false。
- 若两句应共用同一镜头证据，后一句设 must_merge_with_next=true（会并入前句）。
- 相邻镜头若画面极易重复，设 adjacent_difficulty=hard，并指定不同的 preferred_folders。

每段 segments_plan 字段：
- line：口播短句
- module_id：M1-M6
- intent：这句要证明什么
- preferred_folders：优先素材目录（1-2个）
- avoid_folders：应避开的目录
- visual_query / required_tags / preferred_tags / avoid_tags / shot_type / emotion
- duration_hint_sec：建议秒数
- adjacent_difficulty：normal 或 hard
- must_merge_with_next：是否与下一句合并

只输出严格 JSON：
{{"summary":"整段编导意图一句话","segments_plan":[{{"line":"...","module_id":"M1","intent":"...","preferred_folders":["牙刷使用"],"avoid_folders":[],"visual_query":"...","required_tags":["..."],"preferred_tags":["..."],"avoid_tags":["..."],"shot_type":"...","emotion":"...","duration_hint_sec":3,"adjacent_difficulty":"normal","must_merge_with_next":false}}]}}

台词：
{script_text}
"""


def analyze_script(
    *,
    title: str,
    script_text: str,
    duration: int,
    structure_template: str,
    platform: str,
    model_settings: dict[str, Any],
) -> dict[str, Any] | None:
    """调用文本 LLM 做整段编导分析，失败时返回 None。"""
    script_text = (script_text or "").strip()
    if not script_text or not llm.is_configured(model_settings):
        return None

    prompt = build_director_prompt(
        title=title,
        script_text=script_text,
        duration=duration,
        structure_template=structure_template,
        platform=platform,
    )
    try:
        content = llm.chat(
            model_settings,
            [
                {"role": "system", "content": "你是短视频编导，只输出可解析的 JSON。"},
                {"role": "user", "content": prompt},
            ],
            temperature=0.2,
            max_tokens=3200,
            timeout=90,
        )
    except Exception:
        return None

    parsed = _parse_director_response(content)
    raw_plan = parsed.get("segments_plan")
    if not isinstance(raw_plan, list):
        raw_plan = extract_line_requirement_items(content)
        if raw_plan and not any(item.get("module_id") for item in raw_plan):
            return None
    plan = _normalize_plan_items(raw_plan, script_text=script_text)
    if len(plan) < 2:
        return None

    return {
        "enabled": True,
        "summary": str(parsed.get("summary") or "").strip(),
        "segment_count": len(plan),
        "model": str(model_settings.get("model") or ""),
        "segments_plan": plan,
    }


def plan_to_line_items(plan: dict[str, Any]) -> list[dict[str, Any]]:
    """把编导计划转成 storyboard_from_line_items 可消费的 items。"""
    items: list[dict[str, Any]] = []
    for entry in plan.get("segments_plan") or []:
        if not isinstance(entry, dict):
            continue
        line = str(entry.get("line") or "").strip()
        if not line:
            continue
        module_id = str(entry.get("module_id") or "").upper()
        module = script_modules.module_by_id(module_id) if module_id else None
        items.append({
            "line": line,
            "module_id": module_id,
            "module_name": module.get("name", "") if module else "",
            "preferred_folders": list(entry.get("preferred_folders") or []),
            "avoid_folders": list(entry.get("avoid_folders") or []),
            "visual_query": entry.get("visual_query") or "",
            "required_tags": entry.get("required_tags") or [],
            "preferred_tags": entry.get("preferred_tags") or [],
            "avoid_tags": entry.get("avoid_tags") or [],
            "shot_type": entry.get("shot_type") or "",
            "emotion": entry.get("emotion") or "",
            "adjacent_difficulty": entry.get("adjacent_difficulty") or "normal",
            "director_plan": {
                "intent": entry.get("intent") or "",
                "preferred_folders": list(entry.get("preferred_folders") or []),
                "avoid_folders": list(entry.get("avoid_folders") or []),
                "duration_hint_sec": entry.get("duration_hint_sec"),
                "adjacent_difficulty": entry.get("adjacent_difficulty") or "normal",
            },
        })
    return items