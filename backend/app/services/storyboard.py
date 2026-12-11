from __future__ import annotations

import json
import re
from typing import Any

from . import line_requirements, llm


VISUAL_TAGS_BY_TYPE: dict[str, list[str]] = {
    "pain_hook": ["痛点展示", "人物开场"],
    "problem_explain": ["痛点展示", "小镜头"],
    "product_intro": ["产品展示", "人物开场"],
    "product_demo": ["使用过程", "产品展示", "档位调节"],
    "proof": ["气泡水花", "吐脏水", "使用后效果"],
    "cta": ["达人 CTA", "产品展示"],
}

PROFILES: dict[str, list[tuple[str, str, float]]] = {
    "带货种草": [
        ("pain_hook", "痛点钩子", 0.12),
        ("product_intro", "产品引出", 0.18),
        ("product_demo", "使用演示", 0.28),
        ("proof", "效果证明", 0.27),
        ("cta", "福利 CTA", 0.15),
    ],
    "测评讲解": [
        ("pain_hook", "问题引入", 0.10),
        ("problem_explain", "问题解释", 0.18),
        ("product_intro", "产品信息", 0.20),
        ("product_demo", "实测过程", 0.28),
        ("proof", "效果结论", 0.16),
        ("cta", "购买建议", 0.08),
    ],
    "直播引流": [
        ("pain_hook", "强钩子", 0.15),
        ("product_intro", "爆品展示", 0.20),
        ("proof", "效果证明", 0.25),
        ("product_demo", "使用场景", 0.20),
        ("cta", "直播福利", 0.20),
    ],
}


# 信息流短视频单镜头通常 2-4 秒，超过此值的分镜段会被按台词标点再切
MAX_SEGMENT_SECONDS = 4.5
MAX_SEMANTIC_LINE_CHARS = 20

CORE_FEATURE_MARKERS = (
    "软硬识别",
    "自动降震",
    "牙龈",
    "五档",
    "档位",
    "力度",
    "探照灯",
    "小镜子",
    "清洁头",
    "配件",
    "一整套",
    "69",
    "直播间",
    "正品",
    "源头工厂",
    "品牌",
    "机身",
)


def split_lines(script_text: str) -> list[str]:
    text = re.sub(r"\s+", " ", script_text.strip())
    if not text:
        return []
    # 逗号和强句末标点都是自动分镜断点；顿号仍保留在同一分句内。
    return [
        part.strip()
        for part in re.findall(r"[^，,。！？!?；;\n]+[，,。！？!?；;]?", text)
        if _content_length(part) > 0
    ]


def fallback_semantic_lines(script_text: str) -> list[str]:
    """模型分句不可用时，使用同一套语义后处理做稳定兜底。"""
    coarse = split_lines(script_text)
    if not coarse:
        coarse = _semantic_parts(script_text)
    return normalize_semantic_lines(coarse)


def _content_length(text: str) -> int:
    return len(re.sub(r"[\s，,。！？!?；;:：、]", "", str(text or "")))


def _semantic_parts(text: str) -> list[str]:
    return [
        part.strip()
        for part in re.findall(r"[^，,。！？!?；;]+[，,。！？!?；;]?", text)
        if _content_length(part) > 0
    ]


def _feature_markers(text: str) -> set[str]:
    return {marker for marker in CORE_FEATURE_MARKERS if marker in text}


def _split_known_inline_boundaries(text: str) -> list[str]:
    """模型偶尔会吞掉标点，这里补识别常见的新镜头起点。"""
    boundaries = ("新手", "长辈", "不是震感", "三看", "二看", "一看", "想入手")
    for boundary in boundaries:
        pos = text.find(boundary)
        if pos <= 0:
            continue
        head = text[:pos]
        tail = text[pos:]
        if _content_length(head) >= 6 and (_feature_markers(head) or boundary.endswith("看")):
            return [head, tail]
    return [text]


def _should_start_new_semantic_line(current: str, part: str) -> bool:
    if not current:
        return False
    current_len = _content_length(current)
    combined_len = _content_length(current + part)
    current_markers = _feature_markers(current)
    part_markers = _feature_markers(part)
    has_distinct_feature = bool(current_markers and part_markers - current_markers)
    if has_distinct_feature and current_len >= 8:
        return True
    return combined_len > MAX_SEMANTIC_LINE_CHARS


def _split_overlong_semantic_line(line: str) -> list[str]:
    """按每个逗号或强句末标点拆分；顿号不拆。"""
    text = str(line or "").strip()
    if not text:
        return []
    parts = [
        part.strip()
        for part in re.findall(r"[^，,。！？!?；;\n]+[，,。！？!?；;]?", text)
        if _content_length(part) > 0
    ]
    return parts or [text]


def _merge_incomplete_sentence_fragments(lines: list[str]) -> list[str]:
    """把模型在逗号/顿号处分开的碎片重新拼回完整句子。"""
    merged: list[str] = []
    current = ""
    for line in lines:
        current += str(line or "").strip()
        if re.search(r"[。！？!?；;][\"'”’）)]*$", current):
            merged.append(current)
            current = ""
    if current:
        if merged and not re.search(r"[。！？!?；;][\"'”’）)]*$", merged[-1]):
            merged[-1] += current
        else:
            merged.append(current)
    return [line for line in merged if _content_length(line) > 0]


def _attach_transition(lead: str, detail: str, max_chars: int = 26) -> tuple[str, str]:
    """让“二看核心功能，”携带下一句的首个完整信息点。"""
    parts = _semantic_parts(detail)
    if not parts:
        return lead + detail, ""
    taken: list[str] = []
    while parts:
        candidate = lead + "".join(taken) + parts[0]
        if taken and _content_length(candidate) > max_chars:
            break
        taken.append(parts.pop(0))
        if _content_length(lead + "".join(taken)) >= 16:
            break
    return lead + "".join(taken), "".join(parts)


def normalize_semantic_lines(lines: list[str]) -> list[str]:
    """统一按逗号/句末标点分段，顿号内的并列词保持在一起。"""
    cleaned = [re.sub(r"\s+", "", str(line or "")).strip() for line in lines]
    cleaned = [line for line in cleaned if _content_length(line) > 0]
    result: list[str] = []
    for line in cleaned:
        result.extend(_split_overlong_semantic_line(line))
    return [line for line in result if _content_length(line) > 0]


def distribute_script(script_text: str, weights: list[float]) -> list[str]:
    """把整段台词按各段时长权重比例分配到 N 段，在标点/空格边界切分。

    关键：保留标点符号在单元中，避免后续 _split_seg_line 找不到断句点而硬切词。
    """
    text = re.sub(r"\s+", " ", script_text.strip())
    n = len(weights)
    if not text or n == 0:
        return [""] * n

    # 按标点切分，但保留标点附在前一个单元末尾
    # "姐妹们，你们好！" → ["姐妹们，", "你们好！"]
    units = re.findall(r'[^。！？!?；;.\n，,、\s]+[。！？!?；;.\n，,、\s]*', text)
    units = [u for u in units if u.strip()]
    if not units:
        return [""] * n

    total_chars = sum(len(u) for u in units)
    weight_sum = sum(weights) or 1.0

    # 单元数 < 段数：按字数硬切（保留原文标点）
    if len(units) < n:
        result: list[str] = []
        cur = 0
        for i in range(n):
            if i == n - 1:
                result.append(text[cur:])
            else:
                target = int(len(text) * weights[i] / weight_sum)
                result.append(text[cur:cur + target])
                cur += target
        return result

    result: list[str] = []
    cur_idx = 0
    for i in range(n):
        target = total_chars * weights[i] / weight_sum
        seg_text = ""
        while cur_idx < len(units):
            remaining_segs = n - i - 1
            if remaining_segs > 0 and len(units) - cur_idx <= remaining_segs:
                break
            if not seg_text or len(seg_text) < target * 0.7:
                seg_text += units[cur_idx]
                cur_idx += 1
            elif len(seg_text) + len(units[cur_idx]) <= target * 1.3:
                seg_text += units[cur_idx]
                cur_idx += 1
            else:
                break
        result.append(seg_text)

    while cur_idx < len(units):
        result[-1] += units[cur_idx]
        cur_idx += 1

    return result


def _split_seg_line(line: str, duration: float, max_sec: float) -> list[tuple[str, float, float]]:
    """按每个逗号或强句末标点拆分；顿号不拆。"""
    line = (line or "").strip()
    if not line:
        return [(line, 0.0, duration)]
    parts = _split_overlong_semantic_line(line)
    if len(parts) <= 1:
        return [(line, 0.0, duration)]
    total_chars = sum(len(p) for p in parts)
    if total_chars == 0:
        return [(line, 0.0, duration)]

    result: list[tuple[str, float, float]] = []
    cur = 0.0
    for p in parts:
        frac = len(p) / total_chars
        seg_dur = duration * frac
        result.append((p, round(cur, 2), round(cur + seg_dur, 2)))
        cur += seg_dur
    # 对齐末尾到原段 end
    if result:
        result[-1] = (result[-1][0], result[-1][1], round(duration, 2))

    return result


def split_long_segments(
    segments: list[dict[str, Any]], max_sec: float = MAX_SEGMENT_SECONDS
) -> list[dict[str, Any]]:
    """把超过 max_sec 的分镜段按台词标点切成多段，子段继承 type/label/visual_tags/priority。重新编号 id。

    信息流视频画面切换快，单镜头>5秒观众会划走。在分镜生成后做这一步，
    保证每段台词对应一个短画面，渲染时每段匹配独立素材。
    """
    out: list[dict[str, Any]] = []
    for seg in segments:
        line = seg.get("line", "") or ""
        start = float(seg.get("start", 0))
        end = float(seg.get("end", start))
        duration = end - start
        subs = _split_seg_line(line, duration, max_sec)
        if len(subs) <= 1:
            out.append(seg)
            continue

        for sub_text, sub_off_s, sub_off_e in subs:
            new_seg = {**seg}
            new_seg["line"] = sub_text
            new_seg["start"] = round(start + sub_off_s, 2)
            new_seg["end"] = round(start + sub_off_e, 2)
            new_seg["duration"] = round(new_seg["end"] - new_seg["start"], 2)
            # 清空候选，切分后需要重新匹配素材
            new_seg["candidates"] = []
            new_seg["selected_material_id"] = None
            out.append(new_seg)

    # 重新编号
    for i, seg in enumerate(out, 1):
        seg["id"] = i
    return out


def allocate_times(duration: int, weights: list[float]) -> list[tuple[float, float]]:
    raw = [max(2, round(duration * weight, 1)) for weight in weights]
    factor = duration / sum(raw)
    lengths = [round(value * factor, 1) for value in raw]
    diff = round(duration - sum(lengths), 1)
    lengths[-1] = round(lengths[-1] + diff, 1)
    cursor = 0.0
    ranges: list[tuple[float, float]] = []
    for length in lengths:
        start = cursor
        end = round(min(duration, start + length), 1)
        ranges.append((start, end))
        cursor = end
    ranges[-1] = (ranges[-1][0], float(duration))
    return ranges


def fallback_line(segment_type: str) -> str:
    return {
        "pain_hook": "这个问题很多人每天都会遇到，但普通方法很难解决。",
        "problem_explain": "关键是细节位置清理不到位，所以效果一直不明显。",
        "product_intro": "这款产品的优势是操作简单，画面效果也很直观。",
        "product_demo": "实际使用时可以看到过程很清楚，适合做短视频展示。",
        "proof": "通过前后对比和细节特写，观众能快速看到变化。",
        "cta": "想了解活动和福利，可以直接去直播间看看。",
    }.get(segment_type, "这里展示对应的信息点。")


def storyboard_from_lines(
    lines: list[str],
    title: str,
    duration: int,
    structure_template: str,
    platform: str,
) -> dict[str, Any]:
    """用 LLM 断好的句子直接生成分镜——每句一段，时长按字数比例分配。

    相比 rule_based_storyboard 的"按结构权重硬切时间+distribute_script按权重分配台词"，
    这里每句本身就是语义完整的，不再做二次切分。
    """
    lines = normalize_semantic_lines(lines)
    profile = PROFILES.get(structure_template, PROFILES["带货种草"])
    n = len(lines)
    if n == 0:
        return rule_based_storyboard(title, duration, "", structure_template, platform)

    # 按字数比例分配时长（每句至少 1.5 秒）
    char_counts = [max(1, len(line)) for line in lines]
    total_chars = sum(char_counts)
    min_dur = 1.5
    min_total = min_dur * n
    if min_total >= duration:
        # 时长不够，每句给最小时长
        durations = [min_dur] * n
        durations[-1] = duration - min_dur * (n - 1)
    else:
        remaining = duration - min_total
        durations = [min_dur + remaining * c / total_chars for c in char_counts]

    # 累计权重边界，用于按时间位置映射 type/label
    cumulative: list[tuple[float, str, str]] = []
    acc = 0.0
    for seg_type, label, weight in profile:
        acc += weight
        cumulative.append((acc, seg_type, label))

    segments: list[dict[str, Any]] = []
    cursor = 0.0
    for i, line in enumerate(lines):
        seg_dur = round(durations[i], 2)
        start = round(cursor, 2)
        end = round(min(duration, cursor + seg_dur), 2)
        mid_ratio = (cursor + seg_dur / 2) / duration if duration > 0 else 0
        seg_type, label = "product_demo", "产品展示"
        for threshold, st, lb in cumulative:
            if mid_ratio <= threshold / sum(w for _, _, w in profile):
                seg_type, label = st, lb
                break
        segments.append({
            "id": i + 1,
            "start": start,
            "end": end,
            "duration": round(end - start, 2),
            "type": seg_type,
            "label": label,
            "line": line,
            "visual_tags": VISUAL_TAGS_BY_TYPE.get(seg_type, ["产品展示"]),
            "priority": "high" if i < 3 else "medium",
            "candidates": [],
            "selected_material_id": None,
        })
        cursor = end

    # 确保最后一段对齐到总时长
    if segments:
        segments[-1]["end"] = float(duration)
        segments[-1]["duration"] = round(segments[-1]["end"] - segments[-1]["start"], 2)

    # LLM 分句路径同样做长镜头兜底，避免一个分镜占用过长视频素材。
    segments = split_long_segments(segments)

    return {
        "title": title or "未命名视频",
        "duration": duration,
        "platform": platform,
        "structure_template": structure_template,
        "segments": segments,
    }


def extract_lines_json(text: str) -> list[str]:
    """Parse a model response containing either {"lines": [...]} or a raw list."""
    fenced = re.search(r"```json\s*(.*?)\s*```", text, flags=re.S | re.I)
    if fenced:
        text = fenced.group(1)
    else:
        obj_start = text.find("{")
        obj_end = text.rfind("}")
        arr_start = text.find("[")
        arr_end = text.rfind("]")
        if obj_start >= 0 and obj_end >= obj_start:
            text = text[obj_start : obj_end + 1]
        elif arr_start >= 0 and arr_end >= arr_start:
            text = text[arr_start : arr_end + 1]
    data = json.loads(text)
    raw_lines = data.get("lines") if isinstance(data, dict) else data
    if not isinstance(raw_lines, list):
        return []
    return [str(line).strip() for line in raw_lines if str(line).strip()]


def extract_line_requirement_items(text: str) -> list[dict[str, Any]]:
    fenced = re.search(r"```(?:json)?\s*(.*?)\s*```", text, flags=re.S | re.I)
    if fenced:
        text = fenced.group(1)
    else:
        obj_start = text.find("{")
        obj_end = text.rfind("}")
        arr_start = text.find("[")
        arr_end = text.rfind("]")
        if obj_start >= 0 and obj_end >= obj_start:
            text = text[obj_start : obj_end + 1]
        elif arr_start >= 0 and arr_end >= arr_start:
            text = text[arr_start : arr_end + 1]
    data = json.loads(text)
    raw_items = data.get("segments") if isinstance(data, dict) else data
    if not isinstance(raw_items, list):
        return []
    items: list[dict[str, Any]] = []
    for item in raw_items:
        if isinstance(item, str):
            line = item.strip()
            if line:
                items.append({"line": line})
            continue
        if not isinstance(item, dict):
            continue
        line = str(item.get("line") or item.get("text") or "").strip()
        if line:
            items.append({**item, "line": line})
    return items


def _unique_strings(values: list[Any]) -> list[str]:
    return list(dict.fromkeys(str(value).strip() for value in values if str(value).strip()))


def _requirement_from_ai_item(item: dict[str, Any], segment: dict[str, Any], title: str) -> dict[str, Any]:
    fallback = line_requirements.fallback_requirement(segment, title)
    line = str(segment.get("line") or "")
    has_hard_rule = line_requirements._has_specific_rule(line)
    required = _unique_strings(list(item.get("required_tags") or []))
    preferred = _unique_strings(list(item.get("preferred_tags") or []))
    avoid = _unique_strings(list(item.get("avoid_tags") or []))
    if not required and not preferred:
        return fallback
    if has_hard_rule:
        preferred = _unique_strings(required + preferred)
        required = list(fallback.get("required_tags") or [])
    return {
        **fallback,
        "_source_line": line,
        "visual_query": str(item.get("visual_query") or fallback.get("visual_query") or segment.get("line") or ""),
        "required_tags": required or list(fallback.get("required_tags") or []),
        "preferred_tags": _unique_strings(list(fallback.get("preferred_tags") or []) + preferred),
        "avoid_tags": _unique_strings(list(fallback.get("avoid_tags") or []) + avoid),
        "shot_type": str(item.get("shot_type") or fallback.get("shot_type") or "产品近景"),
        "emotion": str(item.get("emotion") or fallback.get("emotion") or segment.get("label") or ""),
        "duration_target": float(segment.get("duration") or fallback.get("duration_target") or 3.0),
    }


def storyboard_from_line_items(
    items: list[dict[str, Any]],
    title: str,
    duration: int,
    structure_template: str,
    platform: str,
    *,
    director_analysis: dict[str, Any] | None = None,
) -> dict[str, Any]:
    lines = [str(item.get("line") or "").strip() for item in items if str(item.get("line") or "").strip()]
    data = storyboard_from_lines(lines, title, duration, structure_template, platform)
    for index, segment in enumerate(data.get("segments", [])):
        item = items[index] if index < len(items) else {}
        requirement = _requirement_from_ai_item(item, segment, title)
        segment["requirements"] = requirement
        tags = _unique_strings(
            list(requirement.get("required_tags") or [])
            + list(requirement.get("preferred_tags") or [])
        )
        if tags:
            segment["visual_tags"] = tags
        module_id = str(item.get("module_id") or "").upper()
        if module_id:
            segment["module_id"] = module_id
            segment["module_name"] = str(item.get("module_name") or "")
            segment["module_confidence"] = 0.95
            segment["module_reason"] = str(
                (item.get("director_plan") or {}).get("intent")
                or item.get("intent")
                or "编导分析"
            )
        preferred_folders = _unique_strings(list(item.get("preferred_folders") or []))
        if preferred_folders:
            segment["preferred_folders"] = preferred_folders
        avoid_folders = _unique_strings(list(item.get("avoid_folders") or []))
        if avoid_folders:
            segment["avoid_folders"] = avoid_folders
        director_plan = item.get("director_plan")
        if isinstance(director_plan, dict) and director_plan:
            segment["director_plan"] = director_plan
        adjacent = str(item.get("adjacent_difficulty") or "").strip().lower()
        if adjacent in {"hard", "normal"}:
            segment["adjacent_difficulty"] = adjacent
    if director_analysis:
        data["director_analysis"] = director_analysis
    return data


def generate_storyboard_data(
    *,
    title: str,
    duration_seconds: int,
    script_text: str,
    structure_template: str,
    platform: str,
    use_model: bool,
    material_root: str = "",
    script_segments: list[dict[str, Any]] | None = None,
    model_settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """与 /api/storyboards/generate 相同的分镜生成逻辑。"""
    from .settings import get_text_settings

    settings = model_settings or get_text_settings()
    if script_segments:
        data = storyboard_from_timeline(
            script_segments,
            title,
            structure_template,
            platform,
        )
    elif use_model:
        director_plan = None
        semantic_items: list[dict[str, Any]] = []
        if settings.get("enable_director_analysis"):
            from . import director_analysis

            director_plan = director_analysis.analyze_script(
                title=title,
                script_text=script_text,
                duration=duration_seconds,
                structure_template=structure_template,
                platform=platform,
                model_settings=settings,
            )
            if director_plan:
                semantic_items = director_analysis.plan_to_line_items(director_plan)
        if not semantic_items:
            semantic_items = model_split_with_requirements(
                title=title,
                script_text=script_text,
                duration=duration_seconds,
                structure_template=structure_template,
                platform=platform,
                model_settings=settings,
            )
            director_plan = None
        if semantic_items:
            data = storyboard_from_line_items(
                items=semantic_items,
                title=title,
                duration=duration_seconds,
                structure_template=structure_template,
                platform=platform,
                director_analysis=director_plan,
            )
        else:
            semantic_lines = model_split_lines(
                script_text=script_text,
                duration=duration_seconds,
                structure_template=structure_template,
                platform=platform,
                model_settings=settings,
            )
            if semantic_lines:
                data = storyboard_from_lines(
                    lines=semantic_lines,
                    title=title,
                    duration=duration_seconds,
                    structure_template=structure_template,
                    platform=platform,
                )
            else:
                data = rule_based_storyboard(
                    title,
                    duration_seconds,
                    script_text,
                    structure_template,
                    platform,
                )
    else:
        data = rule_based_storyboard(
            title,
            duration_seconds,
            script_text,
            structure_template,
            platform,
        )
    if material_root.strip():
        from . import script_modules

        data["material_root"] = script_modules.resolve_material_root(material_root)
    data["_script_text"] = script_text
    return data


def model_split_with_requirements(
    *,
    title: str,
    script_text: str,
    duration: int,
    structure_template: str,
    platform: str,
    model_settings: dict[str, Any],
) -> list[dict[str, Any]]:
    """Use one LLM call for both semantic splitting and visual requirements."""
    script_text = (script_text or "").strip()
    if not script_text or not llm.is_configured(model_settings):
        return []

    prompt = f"""你是短视频带货剪辑策划。请一次性完成两件事：
1. 把台词拆成适合逐镜头剪辑的语义完整短句。
2. 为每句生成画面匹配需求。

产品：{title}
平台：{platform}
结构：{structure_template}
目标时长：{duration}秒

分句要求：
- 只分句，不改写、不增删卖点、不改产品名。
- 每个中文逗号“，”或英文逗号“,”后都必须分句；句号、问号、感叹号和分号也分句。
- 顿号“、”不能分句，顿号连接的并列词必须保持在同一段。
- 禁止出现“认准正品不踩”/“坑。”这种断词，应保留“认准正品不踩坑”。
- “震动清洁设计/高频震动/超声波清洁”应匹配水花、气泡、超声波效果证明画面。
- 不在字词中间硬切。

画面需求字段：
- visual_query：用于检索素材的画面描述，写主体+动作+镜头类型。
- required_tags：必须出现的画面主体或动作，1到2个。
- preferred_tags：可加分的画面标签，3到6个。
- avoid_tags：容易误选的画面标签。
- shot_type：镜头类型。
- emotion：这句在视频里的作用。

只输出严格 JSON：
{{"segments":[{{"line":"短句","visual_query":"...","required_tags":["..."],"preferred_tags":["..."],"avoid_tags":["..."],"shot_type":"...","emotion":"..."}}]}}

台词：
{script_text}
"""
    try:
        content = llm.chat(
            model_settings,
            [
                {"role": "system", "content": "你只输出可解析的 JSON。"},
                {"role": "user", "content": prompt},
            ],
            temperature=0.15,
            max_tokens=2600,
            timeout=75,
        )
        items = extract_line_requirement_items(content)
        if not items:
            return []
        normalized_lines = normalize_semantic_lines([str(item.get("line") or "") for item in items])
        if len(normalized_lines) != len(items):
            return [{"line": line} for line in normalized_lines]
        for item, line in zip(items, normalized_lines):
            item["line"] = line
        return items
    except Exception:
        return []


def model_split_lines(
    *,
    script_text: str,
    duration: int,
    structure_template: str,
    platform: str,
    model_settings: dict[str, Any],
) -> list[str]:
    """Use the text LLM only for semantic line breaking.

    The model does not decide timing, labels, or materials here. It only returns
    complete spoken lines; storyboard_from_lines keeps the deterministic timing
    and visual-tag behavior.
    """
    script_text = (script_text or "").strip()
    if not script_text or not llm.is_configured(model_settings):
        return []

    prompt = f"""你是短视频口播分句助手。请把下面台词切成适合逐镜头剪辑的语义完整短句。

要求：
- 只做分句，不改写、不增删卖点、不改产品名。
- 每句必须能独立匹配一个画面，不能把固定词组切开。
- 每个中文逗号“，”或英文逗号“,”后都必须分句；句号、问号、感叹号和分号也分句。
- 顿号“、”不能分句。
- 禁止出现“认准正品不踩”/“坑。”这种断词；应保留为“认准正品不踩坑”。
- 逗号分开的每一段独立匹配画面。
- “直播间/69/一整套/小镜子/清洁头/五档/自动降震/探照灯”等卖点词组不要拆散。
- 不在字词中间硬切。
- 输出严格 JSON：{{"lines":["第一句","第二句"]}}，不要 markdown，不要解释。

平台：{platform}
结构：{structure_template}
目标时长：{duration}秒
台词：
{script_text}
"""
    try:
        content = llm.chat(
            model_settings,
            [
                {"role": "system", "content": "你只输出可解析的 JSON。"},
                {"role": "user", "content": prompt},
            ],
            temperature=0.2,
            max_tokens=1200,
            timeout=60,
        )
        parsed = normalize_semantic_lines(extract_lines_json(content))
        return parsed or fallback_semantic_lines(script_text)
    except Exception:
        return fallback_semantic_lines(script_text)


def storyboard_from_timeline(
    asr_segments: list[dict[str, Any]],
    title: str,
    structure_template: str,
    platform: str,
) -> dict[str, Any]:
    """用 whisper 提取的真实时间线生成分镜——每句台词自带 start/end，一句一段。

    不再按结构模板权重硬切时间，而是用 ASR 返回的真实时间戳。
    段的 type/label 按时间中点在总时长中的位置比例映射到结构模板，
    这样既有真实时间轴又保留了结构标签用于画面匹配。
    """
    if not asr_segments:
        return rule_based_storyboard(title, 30, "", structure_template, platform)

    profile = PROFILES.get(structure_template, PROFILES["带货种草"])
    # 累计权重边界，用于按时间位置映射 type/label
    cumulative: list[tuple[float, str, str]] = []
    acc = 0.0
    for seg_type, label, weight in profile:
        acc += weight
        cumulative.append((acc, seg_type, label))

    total_duration = float(asr_segments[-1].get("end", 0))

    segments: list[dict[str, Any]] = []
    for i, seg in enumerate(asr_segments, 1):
        start = float(seg.get("start", 0))
        end = float(seg.get("end", start))
        text = (seg.get("text") or "").strip()
        if not text:
            continue
        # 按段中点在总时长中的比例映射结构类型
        mid_ratio = ((start + end) / 2) / total_duration if total_duration > 0 else 0
        seg_type = cumulative[-1][1]
        label = cumulative[-1][2]
        for cum_weight, st, lb in cumulative:
            if mid_ratio <= cum_weight:
                seg_type = st
                label = lb
                break
        segments.append(
            {
                "id": i,
                "start": round(start, 1),
                "end": round(end, 1),
                "duration": round(end - start, 1),
                "type": seg_type,
                "label": label,
                "line": text,
                "visual_tags": VISUAL_TAGS_BY_TYPE.get(seg_type, ["产品展示"]),
                "priority": "high" if i <= 3 else "medium",
                "candidates": [],
                "selected_material_id": None,
            }
        )

    # 长段仍做切分（>5 秒的段按标点再切）
    segments = split_long_segments(segments)
    return {
        "title": title or "未命名视频",
        "duration": int(round(total_duration)),
        "platform": platform,
        "structure_template": structure_template,
        "segments": segments,
    }


def rule_based_storyboard(
    title: str,
    duration: int,
    script_text: str,
    structure_template: str,
    platform: str,
) -> dict[str, Any]:
    profile = PROFILES.get(structure_template, PROFILES["带货种草"])
    weights = [item[2] for item in profile]
    ranges = allocate_times(duration, weights)
    # 按各段时长权重把台词分配到每段，避免整段台词塞进第 1 段
    lines = distribute_script(script_text, weights)
    segments: list[dict[str, Any]] = []
    for index, ((segment_type, label, _), (start, end)) in enumerate(zip(profile, ranges), 1):
        line = lines[index - 1] if index - 1 < len(lines) and lines[index - 1] else fallback_line(segment_type)
        segments.append(
            {
                "id": index,
                "start": start,
                "end": end,
                "duration": round(end - start, 1),
                "type": segment_type,
                "label": label,
                "line": line,
                "visual_tags": VISUAL_TAGS_BY_TYPE.get(segment_type, ["产品展示"]),
                "priority": "high" if index <= 3 else "medium",
                "candidates": [],
                "selected_material_id": None,
            }
        )
    # 长段按台词切分，保证每段≤5秒对应独立短画面
    segments = split_long_segments(segments)
    return {
        "title": title or "未命名视频",
        "duration": duration,
        "platform": platform,
        "structure_template": structure_template,
        "segments": segments,
    }


def extract_json(text: str) -> dict[str, Any]:
    fenced = re.search(r"```json\s*(.*?)\s*```", text, flags=re.S | re.I)
    if fenced:
        text = fenced.group(1)
    else:
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end >= start:
            text = text[start : end + 1]
    return json.loads(text)


def normalize_storyboard(data: dict[str, Any], fallback: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(data.get("segments"), list) or not data["segments"]:
        return fallback
    duration = int(data.get("duration") or fallback["duration"])
    normalized = {**fallback, **data, "duration": duration}
    segments = []
    for index, segment in enumerate(data["segments"], 1):
        start = float(segment.get("start", fallback["segments"][min(index - 1, len(fallback["segments"]) - 1)]["start"]))
        end = float(segment.get("end", fallback["segments"][min(index - 1, len(fallback["segments"]) - 1)]["end"]))
        end = min(duration, max(start + 1, end))
        segment_type = segment.get("type") or fallback["segments"][min(index - 1, len(fallback["segments"]) - 1)]["type"]
        segments.append(
            {
                "id": index,
                "start": round(start, 1),
                "end": round(end, 1),
                "duration": round(end - start, 1),
                "type": segment_type,
                "label": segment.get("label") or segment_type,
                "line": segment.get("line") or fallback_line(segment_type),
                "visual_tags": segment.get("visual_tags") or VISUAL_TAGS_BY_TYPE.get(segment_type, ["产品展示"]),
                "priority": segment.get("priority") or "medium",
                "candidates": [],
                "selected_material_id": None,
            }
        )
    normalized["segments"] = segments
    # 长段按台词切分（模型生成的段也可能过长）
    normalized["segments"] = split_long_segments(normalized["segments"])
    return normalized


def _apply_edit(current: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    """把模型改好的分镜重建成干净的连续时间轴（按数组顺序+各段时长重排）。"""
    raw_segments = data.get("segments")
    if not isinstance(raw_segments, list) or not raw_segments:
        return current
    target_duration = int(data.get("duration") or current.get("duration") or 0)
    segments: list[dict[str, Any]] = []
    cursor = 0.0
    for index, seg in enumerate(raw_segments, 1):
        try:
            start = float(seg.get("start", cursor))
            end = float(seg.get("end", start + 2))
            dur = round(end - start, 2) if end > start else 2.0
        except (TypeError, ValueError):
            dur = 2.0
        dur = max(0.5, dur)
        s = round(cursor, 2)
        e = round(cursor + dur, 2)
        cursor = e
        seg_type = seg.get("type") or "product_demo"
        tags = seg.get("visual_tags")
        if not isinstance(tags, list) or not tags:
            tags = VISUAL_TAGS_BY_TYPE.get(seg_type, ["产品展示"])
        segments.append(
            {
                "id": index,
                "start": s,
                "end": e,
                "duration": round(e - s, 2),
                "type": seg_type,
                "label": seg.get("label") or seg_type,
                "line": seg.get("line") or "",
                "visual_tags": tags,
                "priority": seg.get("priority") or "medium",
                "candidates": [],
                "selected_material_id": None,
            }
        )
    result = {**current, "duration": target_duration or int(round(cursor)), "segments": segments}
    # 对话编辑后也做长段切分，保证编辑结果每段≤5秒
    result["segments"] = split_long_segments(result["segments"])
    return result


def edit_storyboard(
    *,
    current: dict[str, Any],
    instruction: str,
    available_tags: list[str],
    model_settings: dict[str, Any],
) -> dict[str, Any]:
    """对话式编辑：根据自然语言指令让模型修改当前分镜。"""
    if not llm.is_configured(model_settings):
        return {"storyboard": current, "changed": False, "note": "未配置文本模型，无法对话编辑"}

    compact = {
        "title": current.get("title"),
        "duration": current.get("duration"),
        "platform": current.get("platform"),
        "segments": [
            {k: seg.get(k) for k in ("id", "start", "end", "type", "label", "line", "visual_tags", "priority")}
            for seg in current.get("segments", [])
        ],
    }
    prompt = f"""你是视频剪辑助手。下面是当前分镜方案和用户的修改指令。
请根据指令修改分镜，输出修改后的完整分镜 JSON（结构与输入一致）。
你可以：调整某段时长(start/end)、改写台词 line、改画面标签 visual_tags、调整段落顺序、增加或删除段落。
要求：
- visual_tags 尽量从给定素材标签里选。
- 段落顺序就是数组顺序；时长用 end-start 体现。
- 只输出 JSON，不要解释、不要 markdown 代码块。

可用素材标签：{available_tags}
当前分镜：{json.dumps(compact, ensure_ascii=False)}
用户指令：{instruction}
"""
    try:
        content = llm.chat(
            model_settings,
            [
                {"role": "system", "content": "你只输出可解析的 JSON。"},
                {"role": "user", "content": prompt},
            ],
            temperature=0.3,
            timeout=60,
        )
        edited = _apply_edit(current, extract_json(content))
        return {"storyboard": edited, "changed": True, "note": "已按指令修改分镜"}
    except Exception as exc:
        return {"storyboard": current, "changed": False, "note": f"修改失败：{exc}"}


def model_storyboard(
    *,
    title: str,
    duration: int,
    script_text: str,
    structure_template: str,
    platform: str,
    available_tags: list[str],
    model_settings: dict[str, Any],
) -> dict[str, Any]:
    fallback = rule_based_storyboard(title, duration, script_text, structure_template, platform)
    if not llm.is_configured(model_settings):
        return fallback

    prompt = f"""
你是短视频剪辑策划。请根据台词、总时长和素材标签生成分镜 JSON。
要求：
- 总时长必须是 {duration} 秒以内，并尽量完整使用。
- 每个 segment 必须包含 id, start, end, type, label, line, visual_tags, priority。
- visual_tags 只能优先使用给定素材标签。
- 输出纯 JSON，不要解释。

标题：{title}
平台：{platform}
结构模板：{structure_template}
素材标签：{available_tags}
台词：{script_text}
"""
    try:
        content = llm.chat(
            model_settings,
            [
                {"role": "system", "content": "你只输出可解析的 JSON。"},
                {"role": "user", "content": prompt},
            ],
            temperature=float(model_settings.get("temperature", 0.4)),
            timeout=60,
        )
        return normalize_storyboard(extract_json(content), fallback)
    except Exception:
        return fallback


_MATCHING_KEYS_TO_CLEAR = (
    "candidates",
    "selected_material_id",
    "selected_folder",
    "clip_start",
    "clip_end",
    "user_trimmed",
    "visual_material_ids",
    "match_warning",
    "folder_route",
    "folder_alternates",
    "folder_confidence",
    "folder_reason",
    "required_material_duration",
    "requirements",
)


def _caption_parts(segment: dict[str, Any]) -> list[dict[str, str]]:
    parts = segment.get("caption_parts")
    if isinstance(parts, list) and parts:
        return [{"line": str(item.get("line") or "")} for item in parts]
    line = str(segment.get("line") or "")
    return [{"line": line}] if line else []


def _strip_matching_state(segment: dict[str, Any]) -> dict[str, Any]:
    result = dict(segment)
    for key in _MATCHING_KEYS_TO_CLEAR:
        result.pop(key, None)
    return result


def _renumber_segments(segments: list[dict[str, Any]]) -> None:
    for index, segment in enumerate(segments, 1):
        segment["id"] = index


def _find_segment_index(segments: list[dict[str, Any]], segment_id: int) -> int:
    return next(
        (index for index, item in enumerate(segments) if int(item.get("id") or 0) == segment_id),
        -1,
    )


def _resolve_segment_index(
    segments: list[dict[str, Any]],
    *,
    segment_id: int | None = None,
    segment_index: int | None = None,
) -> int:
    if segment_id is not None:
        index = _find_segment_index(segments, int(segment_id))
        if index >= 0:
            return index
    if segment_index is not None:
        index = int(segment_index)
        if 0 <= index < len(segments):
            return index
    raise ValueError("指定镜头不存在")


def _pick_split_index(line: str, split_index: int | None) -> int:
    text = str(line or "")
    if not text:
        raise ValueError("台词为空，无法拆分")
    if split_index is not None:
        return max(1, min(len(text), int(split_index)))
    midpoint = len(text) // 2
    for offset in range(len(text)):
        for position in (midpoint + offset, midpoint - offset):
            if 0 < position < len(text) and text[position - 1] in "，,；;、 ":
                return position
    return max(1, midpoint)


def merge_segment_with_next(
    storyboard: dict[str, Any],
    segment_id: int | None = None,
    segment_index: int | None = None,
) -> dict[str, Any]:
    """把指定镜头与下一镜合并为一条，时间线首尾相接，匹配结果清空待重配。"""
    segments = list(storyboard.get("segments") or [])
    index = _resolve_segment_index(
        segments,
        segment_id=segment_id,
        segment_index=segment_index,
    )
    if index >= len(segments) - 1:
        raise ValueError("已经是最后一个镜头，无法与下一镜合并")

    first = segments[index]
    second = segments[index + 1]
    start = float(first.get("start") or 0)
    end = float(second.get("end") or first.get("end") or start)
    if end <= start:
        end = start + float(first.get("duration") or 0) + float(second.get("duration") or 0)

    merged = _strip_matching_state(first)
    merged["line"] = str(first.get("line") or "") + str(second.get("line") or "")
    merged["start"] = round(start, 2)
    merged["end"] = round(end, 2)
    merged["duration"] = round(end - start, 2)
    merged["caption_parts"] = _caption_parts(first) + _caption_parts(second)
    original_ids = list(first.get("original_segment_ids") or [int(first.get("id") or 0)])
    original_ids.append(int(second.get("id") or 0))
    merged["original_segment_ids"] = original_ids
    merged["structure_edited"] = True

    segments = segments[:index] + [merged] + segments[index + 2 :]
    _renumber_segments(segments)
    storyboard["segments"] = segments
    if segments:
        storyboard["duration"] = int(round(float(segments[-1].get("end") or 0)))
    return storyboard


def split_segment(
    storyboard: dict[str, Any],
    segment_id: int | None = None,
    segment_index: int | None = None,
    split_index: int | None = None,
) -> dict[str, Any]:
    """在台词指定位置拆成两镜，时长按有效字数比例分配，匹配结果清空待重配。"""
    segments = list(storyboard.get("segments") or [])
    index = _resolve_segment_index(
        segments,
        segment_id=segment_id,
        segment_index=segment_index,
    )

    segment = segments[index]
    line = str(segment.get("line") or "").strip()
    if _content_length(line) < 4:
        raise ValueError("台词太短，无法拆分")

    start = float(segment.get("start") or 0)
    end = float(segment.get("end") or start)
    duration = max(0.0, end - start)
    if duration < 0.8:
        raise ValueError("镜头时长太短，无法拆分")

    cut_at = _pick_split_index(line, split_index)
    head, tail = line[:cut_at].strip(), line[cut_at:].strip()
    if _content_length(head) < 2 or _content_length(tail) < 2:
        raise ValueError("拆分点过靠边，请把光标放在台词中间后再拆分")

    weight_head = max(1, _content_length(head))
    weight_tail = max(1, _content_length(tail))
    split_time = start + duration * weight_head / (weight_head + weight_tail)

    first = _strip_matching_state(segment)
    first["line"] = head
    first["start"] = round(start, 2)
    first["end"] = round(split_time, 2)
    first["duration"] = round(split_time - start, 2)
    first["caption_parts"] = [{"line": head}]
    first["structure_edited"] = True

    second = _strip_matching_state(segment)
    second["line"] = tail
    second["start"] = round(split_time, 2)
    second["end"] = round(end, 2)
    second["duration"] = round(end - split_time, 2)
    second["caption_parts"] = [{"line": tail}]
    second["structure_edited"] = True
    second.pop("original_segment_ids", None)

    segments = segments[:index] + [first, second] + segments[index + 1 :]
    _renumber_segments(segments)
    storyboard["segments"] = segments
    if segments:
        storyboard["duration"] = int(round(float(segments[-1].get("end") or 0)))
    return storyboard
