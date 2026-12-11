"""台词 → 素材匹配引擎。

匹配策略（按优先级）：
1. 先根据台词意图、文件夹语义、历史标签和镜头属性粗筛候选。
2. 文本 LLM 只对有限候选进行精排。
3. LLM 不可用时，使用同一套可解释规则评分回退。
"""
from __future__ import annotations

import json
import os
import random
import re
import time
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from . import llm
from . import storage
from . import line_requirements
from . import matching_scoring
from . import script_modules
from . import storyboard as storyboard_service
from .materials import search_text_for_score

FOLDER_CACHE_NAMESPACE = "folder-routing-v4"
FOLDER_LINE_CACHE_NAMESPACE = "folder-line-routing-v1"


def _unique(values: list[Any]) -> list[str]:
    return list(dict.fromkeys(str(value).strip() for value in values if str(value).strip()))


def _material_brief(m: dict[str, Any]) -> str:
    """素材的紧凑描述（给 LLM 看）。

    关键：输出相对于扫描根的完整路径，并兼容已有的历史画面描述。
    """
    tags = m.get("tags") or []
    if isinstance(tags, str):
        tags = [t.strip() for t in tags.split("、，,") if t.strip()]
    dur = m.get("duration") or 0

    # 优先用 source_path（子clip存了源文件完整路径），否则用 path
    full_path = m.get("source_path") or m.get("path") or ""
    root = m.get("root") or ""
    if full_path and root:
        try:
            rel = os.path.relpath(full_path, root).replace("\\", "/")
        except ValueError:
            rel = f"{m.get('folder', '')}/{m.get('filename', '')}"
    elif full_path:
        # 没有 root，取最后 4 级路径保留语义
        parts = Path(full_path).parts
        rel = "/".join(parts[-4:]) if len(parts) > 4 else "/".join(parts)
    else:
        rel = f"{m.get('folder', '')}/{m.get('filename', '')}"

    tag_str = "、".join(tags[:8]) if tags else ""
    tag_part = f" | 标签: {tag_str}" if tag_str else ""

    # 历史画面描述仍可作为元数据使用，但生产链不再调用视觉模型。
    vision_desc = (m.get("vision_desc") or "").strip()
    desc_part = f" | 画面: {vision_desc}" if vision_desc else ""

    vision_data = m.get("vision_data") or {}
    structured_terms: list[str] = []
    if isinstance(vision_data, dict):
        for key in ("objects", "actions", "selling_points"):
            value = vision_data.get(key)
            if isinstance(value, list):
                structured_terms.extend(str(item).strip() for item in value if str(item).strip())
        for key in ("scene", "shot_type"):
            if vision_data.get(key):
                structured_terms.append(str(vision_data[key]).strip())
    structured_part = ""
    if structured_terms:
        structured_part = f" | 结构: {'、'.join(list(dict.fromkeys(structured_terms))[:10])}"

    return f"  [{m['id']}] {rel} | {dur:.1f}s{desc_part}{structured_part}{tag_part}"


def _candidate_from_material(
    material: dict[str, Any],
    source: str,
    *,
    clip_start: float | None = None,
) -> dict[str, Any]:
    meta = material.get("_match_meta") or {}
    candidate = {
        "id": material["id"],
        "filename": material["filename"],
        "folder": material["folder"],
        "duration": material["duration"],
        "width": material["width"],
        "height": material["height"],
        "fps": material["fps"],
        "tags": material.get("tags", []),
        "vision_desc": material.get("vision_desc", ""),
        "score": round(float(meta.get("score") or 0), 2),
        "reason": meta.get("reason") or "按画面需求综合评分",
        "score_breakdown": meta.get("score_breakdown") or {},
        "source": source,
    }
    if clip_start is not None:
        candidate["clip_start"] = max(0.0, float(clip_start))
    return candidate


def _prepare_requirements(
    storyboard: dict[str, Any], model_settings: dict[str, Any]
) -> None:
    segments = storyboard.get("segments", [])
    if not segments:
        return
    if all(_has_current_requirement(seg) for seg in segments):
        for seg in segments:
            requirement = line_requirements.enforce_specific_requirement(
                seg,
                str(storyboard.get("title") or ""),
                seg.get("requirements") or {},
            )
            seg["requirements"] = requirement
            seg["visual_tags"] = _unique(
                list(requirement.get("required_tags") or [])
                + list(requirement.get("preferred_tags") or [])
            )
            _apply_learned_visual_hints(seg)
        return
    # 每次匹配都重建需求，确保规则升级和用户修改后的台词立即生效，
    # 不继续复用数据库中可能已经过时的泛化标签。
    requirements = line_requirements.build_line_requirements(
        segments, str(storyboard.get("title") or ""), model_settings,
    )
    for seg, requirement in zip(segments, requirements):
        requirement = line_requirements.enforce_specific_requirement(
            seg,
            str(storyboard.get("title") or ""),
            requirement,
        )
        seg["requirements"] = requirement
        # 保留旧字段供界面和旧版渲染链使用。
        seg["visual_tags"] = list(dict.fromkeys(
            list(requirement.get("required_tags") or [])
            + list(requirement.get("preferred_tags") or [])
        ))
        _apply_learned_visual_hints(seg)


def _has_current_requirement(segment: dict[str, Any]) -> bool:
    requirement = segment.get("requirements")
    if not isinstance(requirement, dict):
        return False
    line = str(segment.get("line") or "")
    if requirement.get("_source_line") != line:
        return False
    if not requirement.get("visual_query"):
        return False
    return bool(requirement.get("required_tags") or requirement.get("preferred_tags"))


def _apply_learned_visual_hints(segment: dict[str, Any]) -> list[str]:
    """把成片学习库的相似台词标签提前注入需求，参与粗筛和最终评分。"""
    learned_tags = _enrich_tags_from_mapping(segment)
    if not learned_tags:
        return []

    existing = set(segment.get("visual_tags", []))
    for tag in learned_tags:
        if tag not in existing:
            segment.setdefault("visual_tags", []).append(tag)
            existing.add(tag)

    requirement = segment.setdefault("requirements", line_requirements.fallback_requirement(segment))
    requirement["preferred_tags"] = _unique(
        list(requirement.get("preferred_tags") or []) + list(learned_tags)
    )
    query_parts = _unique([
        str(requirement.get("visual_query") or ""),
        *list(learned_tags),
    ])
    requirement["visual_query"] = "、".join(query_parts)
    return learned_tags


def _shortlist_materials(
    segments: list[dict[str, Any]],
    materials: list[dict[str, Any]],
    per_segment: int = 8,
    max_total: int = 96,
) -> list[dict[str, Any]]:
    """先结构化粗筛，再让 LLM 精排；杜绝把数千条素材直接塞进上下文。"""
    if not segments or not materials:
        return []

    # 不能让前几句台词先占满 max_total，否则后半段的好素材根本进不了 LLM 上下文。
    # 这里按段轮流取候选，保证每句至少有一批自己的 Top 素材参与精排。
    segment_count = max(1, len(segments))
    fair_limit = max(6, min(per_segment, (max_total // segment_count) + 4))
    ranked_by_segment: list[list[tuple[float, dict[str, Any]]]] = []
    for segment in segments:
        # Do not spend the LLM context on many numbered clips from the same
        # folder.  Give it diverse visual categories; local scoring fills in
        # alternative clips from the chosen category afterwards.
        ranked = _rank_materials(
            segment,
            materials,
            set(),
            min(max(fair_limit * 4, 24), len(materials)),
        )
        diverse: list[tuple[float, dict[str, Any]]] = []
        seen_folders: set[str] = set()
        for item in ranked:
            folder_key = str(item[1].get("folder") or item[1].get("filename") or "")
            if folder_key in seen_folders:
                continue
            seen_folders.add(folder_key)
            diverse.append(item)
            if len(diverse) >= fair_limit:
                break
        if len(diverse) < fair_limit:
            used_ids = {int(item[1]["id"]) for item in diverse}
            diverse.extend(
                item for item in ranked
                if int(item[1]["id"]) not in used_ids
            )
        ranked_by_segment.append(diverse[:fair_limit])

    picked: dict[int, dict[str, Any]] = {}
    for rank_index in range(fair_limit):
        for ranked in ranked_by_segment:
            if rank_index >= len(ranked):
                continue
            _, material = ranked[rank_index]
            picked.setdefault(int(material["id"]), material)
            if len(picked) >= max_total:
                return list(picked.values())
    return list(picked.values()) or materials[:max_total]


_RANDOM = random.SystemRandom()


def _folder_index(materials: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    folders: dict[str, list[dict[str, Any]]] = {}
    for material in materials:
        folder = str(material.get("folder") or "未分类").strip()
        folders.setdefault(folder, []).append(material)
    return folders


def _normalized_folder_name(value: str) -> str:
    return re.sub(r"[\s._\-()（）]+", "", str(value or "")).casefold()


def _resolve_folder_name(
    requested: str,
    folders: dict[str, list[dict[str, Any]]],
) -> str:
    requested = str(requested or "").strip()
    if requested in folders:
        return requested
    normalized = _normalized_folder_name(requested)
    if not normalized:
        return ""
    exact = [name for name in folders if _normalized_folder_name(name) == normalized]
    return exact[0] if len(exact) == 1 else ""


def _random_material_from_folder(
    folder: str,
    requirement: dict[str, Any],
    folders: dict[str, list[dict[str, Any]]],
    used: set[int],
) -> dict[str, Any] | None:
    pool = list(folders.get(folder) or [])
    if not pool:
        return None
    unused = [material for material in pool if int(material["id"]) not in used]
    if unused:
        pool = unused

    scored = [
        (float(matching_scoring.score_material(requirement, material).get("score") or 0), material)
        for material in pool
    ]
    need = max(0.1, float(requirement.get("duration_target") or 3.0))
    scored.sort(
        key=lambda item: (
            -item[0],
            matching_scoring.duration_fit_sort_key(
                _available_material_duration(item[1]), need,
            ),
        ),
    )
    best = scored[0][0]
    eligible = [material for score, material in scored if score >= best - 2.0][:12]
    if not eligible:
        return scored[0][1]
    _sort_materials_by_duration_fit(eligible, need)
    return eligible[0]


def llm_match_storyboard(
    storyboard: dict[str, Any],
    materials: list[dict[str, Any]],
    model_settings: dict[str, Any],
    candidate_count: int = 5,
) -> dict[str, Any] | None:
    """用文本 LLM 一次性为所有台词段选择最匹配的素材。

    LLM 在同一上下文看到全部素材和全部台词，用常识推理做关联，
    天然解决"台词空间 vs 标签空间"的语义鸿沟问题。

    返回 None 表示 LLM 不可用或调用失败，调用方应回退到规则评分。
    """
    if not llm.is_configured(model_settings):
        return None

    segments = storyboard.get("segments", [])
    if not segments or not materials:
        return None

    # 第一阶段：每句粗筛 Top-30；第二阶段才交给 LLM 精排。
    shortlisted = _shortlist_materials(segments, materials)
    material_lines = [_material_brief(m) for m in shortlisted]
    material_block = "\n".join(material_lines)

    # 台词段列表
    seg_lines = []
    for seg in segments:
        reference_examples: list[dict[str, Any]] = []
        try:
            from .learning import match_line_to_visuals

            learned = match_line_to_visuals(str(seg.get("line") or ""), limit=3)
            for example in learned.get("matches", []):
                if not example.get("visual_desc") and not example.get("visual_tags"):
                    continue
                reference_examples.append({
                    "参考台词": example.get("script_line", ""),
                    "同期画面": example.get("visual_desc", ""),
                    "画面标签": example.get("visual_tags", []),
                    "相似度": example.get("score", 0),
                })
        except Exception:
            reference_examples = []
        seg_lines.append(
            f"  段{seg['id']} [{seg.get('label', '')}] "
            f"{seg.get('start', 0):.1f}-{seg.get('end', 0):.1f}s "
            f"({seg.get('duration', 0):.1f}s) | {seg.get('line', '')} | "
            f"画面需求: {json.dumps(seg.get('requirements', {}), ensure_ascii=False)} | "
            f"参考成片配对: {json.dumps(reference_examples, ensure_ascii=False)}"
        )
    seg_block = "\n".join(seg_lines)

    # 把当前素材范围内的真实分类全部给模型。即使某个分类没有进入规则
    # Top-N，模型仍可按台词语义直接选择该文件夹，避免词表漏项造成盲区。
    folder_counts: dict[str, int] = {}
    for m in materials:
        f = m.get("folder") or "未分类"
        folder_counts[f] = folder_counts.get(f, 0) + 1
    folder_summary = "、".join(f"{k}({v}个)" for k, v in sorted(folder_counts.items()))

    title = storyboard.get("title", "")

    prompt = f"""你是专业短视频剪辑师。产品是"{title}"，请根据台词内容从素材库中选择最匹配的画面。

素材文件夹分类：{folder_summary}

选素材原则：
1. 先从“素材文件夹分类”中选择与台词语义最对应的 folder，folder 必须原样输出；已有的"画面"描述只作辅助
2. 台词提到什么动作/场景就配什么画面。说"清洁牙缝"就选画面里有清洁牙齿的素材，说"展示产品"就选画面有产品展示的素材
3. 台词提到刷牙、每天刷牙、刷好几次、普通牙刷时，优先选"普通牙刷使用/刷牙使用"；不要选"人物+产品展示"
4. 台词提到牙缝、刷不到、残渣、食物碎屑、脏东西时，优先选"牙面牙缝特写/牙面牙缝特写清洁脏物"；不要选泛化产品展示
5. 清牙器/洁牙器是超声波洁牙设备，不是冲牙器/水牙线；除非台词明确做对比，否则严禁选择错误产品文件夹
6. 具体功能、动作、部件、场景和促销词，都应优先选择同名、近义或同意图文件夹；不要只依赖示例关键词
7. 不要只看日期、IMG编号或泛化文件夹名；必须优先满足每段的画面需求 required_tags 和 visual_query
8. “参考成片配对”来自用户提供的优质模板；相似台词应优先沿用其中的画面主体、动作和景别，但不要照搬文件名
9. 不同段不要重复用同一个素材；相邻段尽量不要用同一文件夹，但不能因此牺牲明显更匹配的画面
10. clip_start 要选择动作最完整的起点；没有时间信息时填0

素材候选（已从 {len(materials)} 个素材中粗筛出 {len(shortlisted)} 个）：
{material_block}

分镜台词（共 {len(segments)} 段）：
{seg_block}

输出 JSON 数组，每个元素：{{"segment_id": 段号, "folder": "素材文件夹分类中的原名", "material_id": 候选素材ID或0, "clip_start": 起始秒数}}
只输出 JSON。"""

    try:
        content = llm.chat(
            model_settings,
            [
                {"role": "system", "content": "你是视频剪辑助手，只输出可解析的 JSON。"},
                {"role": "user", "content": prompt},
            ],
            temperature=0.2,
            max_tokens=3000,
            timeout=120,
        )
    except Exception:
        return None

    # 解析 LLM 输出
    matches = _parse_llm_matches(content)
    if not matches:
        return None

    # 模型负责选择语义分类；具体文件由本地在该分类内随机挑选。
    match_map: dict[int, tuple[int, float, str]] = {}
    mat_dur_map = {m["id"]: float(m.get("duration") or 0) for m in materials}
    for item in matches:
        seg_id = int(item.get("segment_id") or 0)
        mat_id = int(item.get("material_id") or 0)
        clip_start = float(item.get("clip_start") or 0)
        folder = str(item.get("folder") or "").strip()
        if seg_id and (mat_id or folder):
            mat_dur = mat_dur_map.get(mat_id, 0)
            if mat_dur > 0 and clip_start >= mat_dur:
                clip_start = max(0.0, mat_dur - 1.0)
            match_map[seg_id] = (mat_id, clip_start, folder)

    # 填充 storyboard
    mat_by_id = {m["id"]: m for m in materials}
    materials_by_folder = _folder_index(materials)
    used: set[int] = set()
    used_mat_ids: set[int] = set()
    used_folders: dict[str, int] = {}  # folder -> 最近一次使用的段号
    for seg_idx, seg in enumerate(segments):
        seg_id = seg["id"]

        # 从映射库补充标签（增强候选展示）
        learned_tags = _enrich_tags_from_mapping(seg)
        if learned_tags:
            existing = set(seg.get("visual_tags", []))
            for tag in learned_tags:
                if tag not in existing:
                    seg.setdefault("visual_tags", []).append(tag)
                    existing.add(tag)

        # LLM 选的素材
        llm_pick = match_map.get(seg_id)
        candidates = []

        if llm_pick:
            mat_id, clip_start, requested_folder = llm_pick
            m = mat_by_id.get(mat_id)
            resolved_folder = _resolve_folder_name(requested_folder, materials_by_folder)
            if not resolved_folder and m:
                resolved_folder = str(m.get("folder") or "")
            requirement = seg.get("requirements") or {}
            randomized = _random_material_from_folder(
                resolved_folder,
                requirement,
                materials_by_folder,
                used,
            ) if resolved_folder else None
            if randomized:
                m = randomized
                mat_id = int(m["id"])
                clip_start = 0.0
            if m:
                score_meta = matching_scoring.score_material(requirement, m)
                original_score = float(score_meta.get("score") or 0)
                primary_source = "llm_folder_random" if randomized else "llm_rerank"

                # 检查相邻段是否已用同文件夹素材（防止闪帧）
                folder = m.get("folder", "")
                last_seg = used_folders.get(folder, -99)
                is_adjacent = (seg_idx - last_seg) <= 1 and last_seg >= 0

                if is_adjacent and len(materials) > 10 and not randomized:
                    # 相邻段同文件夹：只有替代镜头分数足够接近时才换，避免为去重牺牲准确度。
                    scored = _rank_materials(
                        seg, materials, used, max(candidate_count * 4, 12)
                    )
                    replacement = None
                    for total, alt_m in scored:
                        alt_folder = alt_m.get("folder", "")
                        if int(alt_m["id"]) == int(mat_id) or alt_folder == folder:
                            continue
                        if float(total) >= max(45.0, original_score - 8.0):
                            replacement = alt_m
                            break
                    if replacement:
                        m = replacement
                        mat_id = replacement["id"]
                        clip_start = 0.0
                        score_meta = m.get("_match_meta") or matching_scoring.score_material(requirement, m)
                        original_score = float(score_meta.get("score") or 0)
                        primary_source = "scoring_diversity"

                if original_score < 45.0 and len(materials) > 5:
                    # LLM 偶尔会被文件名或泛化描述带偏；低分命中时允许高置信候选接管。
                    scored = _rank_materials(
                        seg, materials, used, max(candidate_count * 4, 12)
                    )
                    for total, alt_m in scored:
                        if int(alt_m["id"]) == int(mat_id):
                            continue
                        if float(total) >= max(58.0, original_score + 18.0):
                            m = alt_m
                            mat_id = alt_m["id"]
                            clip_start = 0.0
                            score_meta = m.get("_match_meta") or matching_scoring.score_material(requirement, m)
                            primary_source = "scoring_guard"
                            break

                # LLM 负责精排，最终分数仍使用可解释的统一评分公式。
                m = {**m, "_match_meta": score_meta}
                candidates.append(_candidate_from_material(m, primary_source, clip_start=clip_start))
                used.add(mat_id)
                used_mat_ids.add(mat_id)
                used_folders[m.get("folder", "")] = seg_idx

        # 按同一套可解释规则补充候选，让用户始终有备选。
        scored = _rank_materials(seg, materials, used, candidate_count - 1)
        for total, m in scored:
            if not any(int(c["id"]) == int(m["id"]) for c in candidates):
                candidates.append(_candidate_from_material(m, "scoring"))

        seg["candidates"] = candidates
        if candidates:
            primary_id = int(candidates[0]["id"]) if candidates else 0
            primary_source = str(candidates[0].get("source") or "") if candidates else ""
            candidates.sort(key=lambda item: float(item.get("score") or 0), reverse=True)
            # The LLM selected the semantic folder and the local picker selected
            # a random equivalent clip. Keep that clip first unless a scoring
            # guard found a materially better result.
            if primary_source == "llm_folder_random":
                primary = next((item for item in candidates if int(item["id"]) == primary_id), None)
                if primary and float(primary.get("score") or 0) >= float(candidates[0].get("score") or 0) - 8.0:
                    candidates.remove(primary)
                    candidates.insert(0, primary)
            seg["selected_material_id"] = candidates[0]["id"]
            selected_id = int(candidates[0]["id"])
            used.add(selected_id)
            used_mat_ids.add(selected_id)
            selected_material = mat_by_id.get(selected_id)
            if selected_material:
                used_folders[str(selected_material.get("folder") or "")] = seg_idx
            # LLM 返回的 clip_start 存到 segment 上，renderer 会用
            if candidates[0].get("clip_start") is not None:
                seg["clip_start"] = candidates[0]["clip_start"]

    return storyboard


def _parse_llm_matches(content: str) -> list[dict[str, Any]]:
    """从 LLM 输出解析 JSON 数组。"""
    fenced = re.search(r"```(?:json)?\s*(.*?)\s*```", content, flags=re.S)
    if fenced:
        text = fenced.group(1)
    else:
        start = content.find("[")
        end = content.rfind("]")
        if start >= 0 and end >= start:
            text = content[start:end + 1]
        else:
            return []
    try:
        data = json.loads(text)
        if isinstance(data, list):
            return data
    except (json.JSONDecodeError, ValueError):
        pass
    return []


def _rank_materials(
    segment: dict[str, Any],
    materials: list[dict[str, Any]],
    exclude: set[int],
    limit: int,
) -> list[tuple[float, dict[str, Any]]]:
    """按文件夹语义、历史标签、画质、时长和人工反馈排序。"""
    requirement = segment.get("requirements") or line_requirements.fallback_requirement(segment)
    boosts = storage.material_feedback_boosts([int(m["id"]) for m in materials])
    scored: list[tuple[float, dict[str, Any]]] = []
    for m in materials:
        if m["id"] in exclude:
            continue
        meta = matching_scoring.score_material(
            requirement,
            m,
            human_boost=boosts.get(int(m["id"]), 0.0),
        )
        enriched = {**m, "_match_meta": meta}
        scored.append((float(meta["score"]), enriched))

    need = max(0.1, float(requirement.get("duration_target") or 3.0))
    scored.sort(
        key=lambda item: (
            -item[0],
            matching_scoring.duration_fit_sort_key(
                _available_material_duration(item[1]), need,
            ),
        ),
    )
    return scored[:limit]


def _enrich_tags_from_mapping(segment: dict[str, Any]) -> list[str]:
    """从映射库查相似台词，返回学习到的画面标签（合并到 visual_tags 中增强匹配）。"""
    line = (segment.get("line") or "").strip()
    if not line:
        return []
    try:
        from .learning import match_line_to_visuals

        result = match_line_to_visuals(line, limit=5)
        return list(result.get("tags", []))
    except Exception:
        return []


def _score_aux(segment: dict[str, Any], material: dict[str, Any]) -> float:
    """辅助加分：标签命中 + 时长 + 竖屏 + 帧率。"""
    desired = [str(tag).lower() for tag in segment.get("visual_tags", [])]
    tags = [str(tag).lower() for tag in material.get("tags", [])]
    text = search_text_for_score(material)
    score = 0.0
    for tag in desired:
        if tag in tags:
            score += 6
        if tag and tag in text:
            score += 2
    need = max(0.1, float(segment.get("duration") or 0))
    duration = _available_material_duration(material)
    if need > 0:
        score += matching_scoring.duration_fit_score(duration, need) * 4.0
    width = int(material.get("width") or 0)
    height = int(material.get("height") or 0)
    if height >= width and height > 0:
        score += 1
    return score


def _fallback_match(
    storyboard: dict[str, Any], materials: list[dict[str, Any]], candidate_count: int = 5
) -> dict[str, Any]:
    """回退方案：可解释规则评分 + 相邻文件夹去重。"""
    used: set[int] = set()
    used_folders: dict[str, int] = {}
    segments = storyboard.get("segments", [])
    materials_by_folder = _folder_index(materials)
    for seg_idx, segment in enumerate(segments):
        learned_tags = _enrich_tags_from_mapping(segment)
        if learned_tags:
            existing = set(segment.get("visual_tags", []))
            for tag in learned_tags:
                if tag not in existing:
                    segment.setdefault("visual_tags", []).append(tag)
                    existing.add(tag)

        ranked_pairs = _rank_materials(segment, materials, set(), len(materials))
        ranked: list[dict[str, Any]] = []
        for _, material in ranked_pairs:
            penalty = 1.0 if material["id"] in used else 0.0
            folder = material.get("folder", "")
            if seg_idx - used_folders.get(folder, -99) <= 1 and used_folders.get(folder, -99) >= 0:
                penalty += 1.0
            base_meta = material.get("_match_meta") or matching_scoring.score_material(
                segment.get("requirements") or {}, material,
            )
            meta = {
                **base_meta,
                "score": max(0.0, round(float(base_meta.get("score") or 0) - penalty * 5.0, 2)),
                "score_breakdown": {
                    **(base_meta.get("score_breakdown") or {}),
                    "duplicate_penalty": round(penalty * 5.0, 2),
                },
            }
            if penalty > 0:
                meta["reason"] = f"{base_meta.get('reason') or '按画面语义排序'}；避开重复镜头"
            ranked.append({**material, "_match_meta": meta})
        ranked.sort(key=lambda m: float((m.get("_match_meta") or {}).get("score") or 0), reverse=True)
        if ranked:
            best_folder = str(ranked[0].get("folder") or "")
            random_pick = _random_material_from_folder(
                best_folder,
                segment.get("requirements") or {},
                materials_by_folder,
                used,
            )
            if random_pick:
                picked = next(
                    (m for m in ranked if int(m["id"]) == int(random_pick["id"])),
                    None,
                )
                if picked:
                    ranked.remove(picked)
                    ranked.insert(0, picked)
        candidates = []
        for m in ranked[:candidate_count]:
            source = "scoring_folder_random" if not candidates else "scoring"
            candidates.append(_candidate_from_material(m, source))
        segment["candidates"] = candidates
        if candidates:
            selected = next((c for c in candidates if c["id"] not in used), candidates[0])
            segment["selected_material_id"] = selected["id"]
            used.add(selected["id"])
            sel_mat = next((m for m in materials if m["id"] == selected["id"]), None)
            if sel_mat:
                used_folders[sel_mat.get("folder", "")] = seg_idx
    return storyboard


class FolderRoutingError(RuntimeError):
    """文本 LLM 无法完成真实文件夹路由。"""


def _folder_family_name(folder: str) -> str:
    """把仅用于区分批次/人物的数字后缀合并为语义文件夹族。"""
    value = str(folder or "").strip()
    value = re.sub(r"\s*-\s*副本$", "", value).strip()
    # 只处理带中文语义的目录，避免把纯日期/编号目录错误合并。
    if re.search(r"[\u4e00-\u9fff]", value):
        value = re.sub(r"\.\d+$", "", value).strip()
    return value


def _folder_groups(materials: list[dict[str, Any]]) -> dict[str, list[str]]:
    groups: dict[str, list[str]] = {}
    for material in materials:
        folder = str(material.get("folder") or "未分类").strip()
        family = _folder_family_name(folder)
        groups.setdefault(family, [])
        if folder not in groups[family]:
            groups[family].append(folder)
    return {key: sorted(value) for key, value in sorted(groups.items())}


def _resolve_folder_group(
    requested: str,
    groups: dict[str, list[str]],
) -> tuple[str, list[str]] | None:
    """把 LLM 返回的文件夹族或具体目录严格解析为真实目录集合。"""
    value = str(requested or "").strip()
    if not value:
        return None
    if value in groups:
        return value, groups[value]
    for family, folders in groups.items():
        if value in folders:
            return family, folders
    normalized = _normalized_folder_name(value)
    matches: list[tuple[str, list[str]]] = []
    for family, folders in groups.items():
        if _normalized_folder_name(family) == normalized:
            matches.append((family, folders))
            continue
        if any(_normalized_folder_name(folder) == normalized for folder in folders):
            matches.append((family, folders))
    return matches[0] if len(matches) == 1 else None


def _line_similarity(left: str, right: str) -> float:
    """面向中文短台词的轻量相似度；不把一次人工选择泛化到无关台词。"""
    a = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", "", str(left or "")).lower()
    b = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", "", str(right or "")).lower()
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    ratio = SequenceMatcher(None, a, b).ratio()
    a_pairs = {a[index:index + 2] for index in range(max(1, len(a) - 1))}
    b_pairs = {b[index:index + 2] for index in range(max(1, len(b) - 1))}
    overlap = len(a_pairs & b_pairs) / max(1, len(a_pairs | b_pairs))
    return max(ratio * 0.75 + overlap * 0.25, overlap)


def _manual_feedback_for_line(
    line: str,
    feedback_rows: list[dict[str, Any]],
    groups: dict[str, list[str]],
    *,
    limit: int = 3,
) -> list[dict[str, Any]]:
    ranked: list[tuple[float, dict[str, Any]]] = []
    for row in feedback_rows:
        resolved = _resolve_folder_group(str(row.get("folder") or ""), groups)
        if not resolved:
            continue
        score = _line_similarity(line, str(row.get("script_line") or ""))
        if score < 0.24:
            continue
        ranked.append((score, {
            "script_line": row.get("script_line", ""),
            "folder": resolved[0],
            "material_id": int(row.get("accepted_material_id") or 0),
            "similarity": round(score, 3),
        }))
    ranked.sort(key=lambda item: item[0], reverse=True)
    return [item for _, item in ranked[:limit]]


def _apply_manual_preference(
    line: str,
    route: dict[str, Any],
    groups: dict[str, list[str]],
    feedback_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    """高相似台词优先复用人工选定素材/文件夹；低相似只作为 LLM 参考。"""
    examples = _manual_feedback_for_line(line, feedback_rows, groups, limit=1)
    if not examples or float(examples[0]["similarity"]) < 0.55:
        return route
    example = examples[0]
    resolved = _resolve_folder_group(str(example["folder"]), groups)
    if not resolved:
        return route
    updated = dict(route)
    old_resolved = _resolve_folder_group(str(route.get("family") or ""), groups)
    updated["family"], updated["folders"] = resolved
    updated["alternates"] = [old_resolved] if old_resolved and old_resolved[0] != resolved[0] else []
    updated["preferred_material_id"] = int(example["material_id"])
    updated["learned_preference"] = True
    updated["confidence"] = max(float(route.get("confidence") or 0), float(example["similarity"]))
    updated["reason"] = (
        f"学习人工选择：相似台词曾选择“{resolved[0]}”"
        f"（相似度 {float(example['similarity']) * 100:.0f}%）"
    )
    return updated


def _reference_examples_for_line(line: str, limit: int = 2) -> list[dict[str, Any]]:
    """取当前 Codex 已分析的参考成片配对，只辅助判断文件夹语义。"""
    try:
        from .learning import match_line_to_visuals

        learned = match_line_to_visuals(line, limit=limit)
    except Exception:
        return []
    examples: list[dict[str, Any]] = []
    for item in learned.get("matches", []):
        score = float(item.get("score") or 0)
        if score < 0.5:
            continue
        examples.append({
            "参考台词": item.get("script_line", ""),
            "同期画面": item.get("visual_desc", ""),
            "画面要素": item.get("visual_tags", []),
            "相似度": round(score, 3),
        })
    return examples


def _folder_router_prompt(
    storyboard: dict[str, Any],
    groups: dict[str, list[str]],
    groups_by_module: dict[str, dict[str, list[str]]],
    *,
    correction: str = "",
    target_ids: set[int] | None = None,
) -> str:
    feedback_rows = storage.list_match_feedback_details(limit=300)
    catalog_lines: list[str] = []
    for module in script_modules.modules():
        module_id = str(module["id"])
        catalog_lines.append(f"[{module_id}｜{module['name']}] 只能选择：")
        for family, folders in groups_by_module.get(module_id, {}).items():
            if folders == [family]:
                catalog_lines.append(f"- {family}")
            else:
                catalog_lines.append(f"- {family}（实际目录：{'、'.join(folders)}）")
    segment_lines: list[str] = []
    segments = list(storyboard.get("segments", []))
    for index, segment in enumerate(segments):
        segment_id = int(segment.get("id") or 0)
        if target_ids is not None and segment_id not in target_ids:
            continue
        line = str(segment.get("line") or "").strip()
        references = _reference_examples_for_line(line)
        manual_examples = _manual_feedback_for_line(line, feedback_rows, groups)
        context = ""
        if target_ids is not None:
            previous = str(segments[index - 1].get("line") or "") if index > 0 else ""
            following = str(segments[index + 1].get("line") or "") if index + 1 < len(segments) else ""
            context = f"｜上句：{previous or '无'}｜下句：{following or '无'}"
        segment_lines.append(
            f"- 段{segment.get('id')}｜模块 {segment.get('module_id')} {segment.get('module_name', '')}｜"
            f"需要 {float(segment.get('duration') or 0):.2f}秒｜"
            f"台词：{line}｜参考成片：{json.dumps(references, ensure_ascii=False)}｜"
            f"人工历史选择：{json.dumps(manual_examples, ensure_ascii=False)}{context}"
        )

    correction_block = f"\n上一次输出存在这些问题，请修正：{correction}\n" if correction else ""
    return f"""你是短视频剪辑的“文件夹路由器”。你只负责理解整句台词，并从合法文件夹中选择画面语义最匹配的一类；不要选择具体视频文件。

产品：{storyboard.get('title', '')}

按模块隔离的合法文件夹族（每段只能从自己模块下面选择，folder 必须原样输出）：
{chr(10).join(catalog_lines)}

判断规则：
0. 当前“合法文件夹族”是唯一准入范围；下方语义规则提到的旧目录若不在本次合法列表中，禁止输出，必须改选该模块现有的最接近目录。
1. 必须理解完整句意，动作/功能/问题场景优先于“产品、使用、朋友”等泛词；台词出现与文件夹同义的明确功能时，不得退回泛化的“产品展示”。
2. 提到普通牙刷、每天刷牙、刷不到时，选“普通牙刷使用”；提到牙面牙缝、残渣、脏东西时，选相应牙面牙缝类。
3. 提到五档、按键、力度时选“调节档位”；提到牙龈自动降震、软硬识别时选“软硬物”。
4. 提到高频、震频、振频、超声波、清洁原理、水花或气泡时，必须优先选择对应的“超声波气泡/超声波水花/气泡水花”类，不得选择“产品展示”。
5. 提到“用完、冲一冲、清理干净”时选“使用后展示”；提到吐水或漱口时选“使用吐水展示”。
6. 提到替换头、尖头、平头时选“清洁头”；提到镜子时选“小镜子”。一句同时提到多种配件时，可把另一配件类放在 alternates。
7. 提到人物拿着产品介绍选“人物+产品展示”；只需要产品静物、外观或套装全貌才选“产品展示”。
8. 清牙器不是冲牙器；除非台词明确对比，否则不得选错误产品类别。
9. 钩子句本身没有具体画面词时，要结合紧邻的下一句主题选择问题场景，不要随意退回产品展示。
10. 不要为了避免相邻重复而牺牲语义准确性。每段可给出最多两个语义仍然成立的备选文件夹族。
11. “参考成片”只说明相似台词通常搭配的画面意图，最终 folder 仍必须来自本次合法列表。
12. “人工历史选择”来自用户亲自纠正；语义相似度高时应优先采用其 folder，再结合本句确认。
13. 严禁跨模块选文件夹，即使其他模块存在看起来相近的画面也不能调用。
{correction_block}
分镜台词（只输出下面列出的目标段号）：
{chr(10).join(segment_lines)}

输出 JSON 数组，每段必须恰好一项：
{{"segment_id": 1, "folder": "合法文件夹族原名", "alternates": ["备选文件夹族"], "confidence": 0.95, "reason": "一句话说明画面为何匹配"}}
只输出 JSON，不要输出解释或代码块。"""


def _call_folder_router(
    storyboard: dict[str, Any],
    groups: dict[str, list[str]],
    groups_by_module: dict[str, dict[str, list[str]]],
    model_settings: dict[str, Any],
    *,
    correction: str = "",
    prompt_override: str = "",
    target_ids: set[int] | None = None,
) -> tuple[list[dict[str, Any]], str]:
    prompt = prompt_override or _folder_router_prompt(
        storyboard,
        groups,
        groups_by_module,
        correction=correction,
        target_ids=target_ids,
    )
    content = llm.chat(
        model_settings,
        [
            {"role": "system", "content": "你只做台词到合法文件夹的分类，并严格输出 JSON。"},
            {"role": "user", "content": prompt},
        ],
        temperature=0.1,
        max_tokens=4000,
        timeout=120,
    )
    return _parse_llm_matches(content), content


def _validated_folder_routes(
    storyboard: dict[str, Any],
    groups: dict[str, list[str]],
    groups_by_module: dict[str, dict[str, list[str]]],
    model_settings: dict[str, Any],
) -> dict[int, dict[str, Any]]:
    expected = {int(segment.get("id") or 0) for segment in storyboard.get("segments", [])}
    segment_modules = {
        int(segment.get("id") or 0): str(segment.get("module_id") or "")
        for segment in storyboard.get("segments", [])
    }
    segment_lines = {
        int(segment.get("id") or 0): str(segment.get("line") or "")
        for segment in storyboard.get("segments", [])
    }
    product_context = (
        str(storyboard.get("title") or "")
        + str(storyboard.get("_script_text") or storyboard.get("script_text") or "")
    )

    def incompatible_product_folder(segment_id: int, family: str) -> bool:
        line = segment_lines.get(segment_id, "")
        return "清牙器" in product_context and "冲牙器" in family and "冲牙器" not in line

    def validate(
        rows: list[dict[str, Any]],
        required_ids: set[int] | None = None,
    ) -> tuple[dict[int, dict[str, Any]], list[str], dict[int, str]]:
        routes: dict[int, dict[str, Any]] = {}
        errors: list[str] = []
        invalid_requested: dict[int, str] = {}
        for item in rows:
            if not isinstance(item, dict):
                errors.append("LLM返回了非对象条目，已忽略")
                continue
            try:
                segment_id = int(item.get("segment_id") or 0)
            except (TypeError, ValueError):
                continue
            if segment_id not in expected or segment_id in routes:
                continue
            resolved = _resolve_folder_group(str(item.get("folder") or ""), groups)
            if not resolved:
                invalid_requested[segment_id] = str(item.get("folder") or "")
                errors.append(f"段{segment_id}返回了不存在的文件夹“{item.get('folder', '')}”")
                continue
            family, folders = resolved
            if incompatible_product_folder(segment_id, family):
                invalid_requested[segment_id] = family
                errors.append(
                    f"段{segment_id}是清牙器语境，却错误选择了冲牙器目录“{family}”"
                )
                continue
            module_id = segment_modules.get(segment_id, "")
            allowed = groups_by_module.get(module_id, {})
            if family not in allowed:
                invalid_requested[segment_id] = family
                errors.append(
                    f"段{segment_id}属于{module_id}，却跨模块选择了“{family}”"
                )
                continue
            alternates: list[tuple[str, list[str]]] = []
            raw_alternates = item.get("alternates") or []
            if isinstance(raw_alternates, str):
                raw_alternates = [raw_alternates]
            for value in raw_alternates[:2]:
                alternate = _resolve_folder_group(str(value), groups)
                if (
                    alternate
                    and alternate[0] in allowed
                    and alternate[0] != family
                    and alternate not in alternates
                ):
                    alternates.append(alternate)
            routes[segment_id] = {
                "family": family,
                "folders": folders,
                "alternates": alternates,
                "confidence": max(0.0, min(1.0, float(item.get("confidence") or 0))),
                "reason": str(item.get("reason") or "整句台词语义匹配"),
            }
        missing = sorted((required_ids if required_ids is not None else expected) - set(routes))
        if missing:
            errors.append(f"缺少段号：{missing}")
        return routes, errors, invalid_requested

    def deterministic_route(
        segment_id: int,
        requested: str,
    ) -> dict[str, Any] | None:
        """LLM连续输出非法目录时，只为该段选一个模块内合法兜底，不拖垮整批。"""
        segment = next(
            (row for row in storyboard.get("segments", []) if int(row.get("id") or 0) == segment_id),
            None,
        )
        if not segment:
            return None
        module_id = segment_modules.get(segment_id, "")
        allowed = groups_by_module.get(module_id, {})
        if not allowed:
            return None
        line = str(segment.get("line") or "")
        query = f"{line}{requested}"
        compatible_allowed = [
            item for item in allowed.items()
            if not incompatible_product_folder(segment_id, item[0])
        ] or list(allowed.items())
        ranked = sorted(
            compatible_allowed,
            key=lambda item: (
                _line_similarity(query, item[0]),
                len(set(re.sub(r"\W", "", query)) & set(re.sub(r"\W", "", item[0]))),
            ),
            reverse=True,
        )
        family, folders = ranked[0]
        route = {
            "family": family,
            "folders": folders,
            "alternates": [],
            "confidence": 0.45,
            "reason": f"LLM连续跨模块/缺段，已限制在{module_id}内自动修正；原选择：{requested or '缺失'}",
            "validation_fallback": True,
        }
        return _enforce_explicit_folder_intent(line, route, allowed)

    def cache_rows(routes: dict[int, dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            {
                "segment_id": segment_id,
                "folder": route["family"],
                "alternates": [item[0] for item in route.get("alternates", [])],
                "confidence": route.get("confidence", 0),
                "reason": route.get("reason", ""),
            }
            for segment_id, route in sorted(routes.items())
        ]

    base_prompt = _folder_router_prompt(storyboard, groups, groups_by_module)
    cache_key = storage.matching_cache_key({
        "provider": str(model_settings.get("provider") or ""),
        "base_url": str(model_settings.get("base_url") or "").rstrip("/"),
        "model": str(model_settings.get("model") or ""),
        "temperature": 0.1,
        "prompt": base_prompt,
    })
    cached_rows = storage.get_matching_cache(FOLDER_CACHE_NAMESPACE, cache_key)
    if isinstance(cached_rows, list):
        cached_routes, cached_errors, _ = validate(cached_rows)
        if not cached_errors:
            storyboard.setdefault("match_performance", {})["folder_cache"] = "hit"
            return cached_routes

    segments = list(storyboard.get("segments", []))
    catalog_revision = storage.matching_cache_key(groups_by_module)
    knowledge_revision = storage.matching_knowledge_revision()
    line_keys: dict[int, str] = {}
    for index, segment in enumerate(segments):
        segment_id = int(segment.get("id") or 0)
        line_keys[segment_id] = storage.matching_cache_key({
            "provider": str(model_settings.get("provider") or ""),
            "base_url": str(model_settings.get("base_url") or "").rstrip("/"),
            "model": str(model_settings.get("model") or ""),
            "title": str(storyboard.get("title") or ""),
            "catalog": catalog_revision,
            "knowledge": knowledge_revision,
            "module_id": str(segment.get("module_id") or ""),
            "module_name": str(segment.get("module_name") or ""),
            "duration": round(float(segment.get("duration") or 0), 3),
            "previous": str(segments[index - 1].get("line") or "") if index > 0 else "",
            "line": str(segment.get("line") or ""),
            "following": str(segments[index + 1].get("line") or "") if index + 1 < len(segments) else "",
        })
    cached_values = storage.get_matching_cache_many(
        FOLDER_LINE_CACHE_NAMESPACE, list(line_keys.values()),
    )
    cached_items = [
        {**value, "segment_id": segment_id}
        for segment_id, key in line_keys.items()
        if isinstance((value := cached_values.get(key)), dict)
    ]
    cached_ids = {int(item["segment_id"]) for item in cached_items}
    cached_routes, _, _ = validate(cached_items, cached_ids)
    pending = expected - set(cached_routes)
    routes = dict(cached_routes)
    errors: list[str] = []
    invalid_requested: dict[int, str] = {}
    retry_errors: list[str] = []
    retry_invalid: dict[int, str] = {}
    raw = ""

    if pending:
        try:
            items, raw = _call_folder_router(
                storyboard,
                groups,
                groups_by_module,
                model_settings,
                prompt_override=base_prompt if pending == expected else "",
                target_ids=None if pending == expected else pending,
            )
        except Exception as exc:
            raise FolderRoutingError(f"LLM 文件夹匹配调用失败：{exc}") from exc
        fresh_routes, errors, invalid_requested = validate(items, pending)
        routes.update(fresh_routes)

    unresolved = expected - set(routes)
    if unresolved:
        correction = "；".join(errors) + f"。上次原始输出：{raw[:1200]}"
        try:
            retry_items, _ = _call_folder_router(
                storyboard,
                groups,
                groups_by_module,
                model_settings,
                correction=correction,
                target_ids=unresolved,
            )
        except Exception as exc:
            raise FolderRoutingError(f"LLM 文件夹匹配首次输出无效，重试又失败：{exc}") from exc
        retry_routes, retry_errors, retry_invalid = validate(retry_items, unresolved)
        routes.update(retry_routes)

    combined = routes
    remaining = sorted(expected - set(combined))
    for segment_id in remaining:
        fallback = deterministic_route(
            segment_id,
            retry_invalid.get(segment_id) or invalid_requested.get(segment_id) or "",
        )
        if fallback:
            combined[segment_id] = fallback
    still_missing = sorted(expected - set(combined))
    if still_missing:
        raise FolderRoutingError(
            "LLM 文件夹匹配输出无效："
            + "；".join(retry_errors)
            + f"；无法兜底的段号：{still_missing}"
        )
    storage.save_matching_cache_many(
        FOLDER_LINE_CACHE_NAMESPACE,
        {
            line_keys[segment_id]: cache_rows({segment_id: route})[0]
            for segment_id, route in combined.items()
        },
    )
    storage.save_matching_cache(FOLDER_CACHE_NAMESPACE, cache_key, cache_rows(combined))
    performance = storyboard.setdefault("match_performance", {})
    performance["folder_cache"] = "partial" if cached_routes else "miss"
    performance["folder_line_cache_hits"] = len(cached_routes)
    performance["folder_line_cache_misses"] = len(pending)
    return combined


def _available_material_duration(material: dict[str, Any]) -> float:
    duration = float(material.get("duration") or 0)
    clip_start = float(material.get("clip_start") or 0)
    clip_end = material.get("clip_end")
    if clip_end is not None and float(clip_end) > clip_start:
        return max(0.0, float(clip_end) - clip_start)
    return max(0.0, duration)


def _apply_director_folder_preference(
    segment: dict[str, Any],
    route: dict[str, Any],
    groups: dict[str, list[str]],
) -> dict[str, Any]:
    """编导分析指定的 preferred_folders 优先于 LLM 文件夹路由。"""
    plan = segment.get("director_plan") if isinstance(segment.get("director_plan"), dict) else {}
    preferred_folders = list(segment.get("preferred_folders") or plan.get("preferred_folders") or [])
    avoid_folders = {
        str(folder).strip().casefold()
        for folder in (segment.get("avoid_folders") or plan.get("avoid_folders") or [])
        if str(folder).strip()
    }
    for folder in preferred_folders:
        if str(folder).strip().casefold() in avoid_folders:
            continue
        resolved = _resolve_folder_group(str(folder), groups)
        if not resolved or route.get("family") == resolved[0]:
            continue
        updated = dict(route)
        updated["family"], updated["folders"] = resolved
        updated["reason"] = f"编导指定目录「{resolved[0]}」；{updated.get('reason', '')}"
        return updated
    return route


def _enforce_explicit_folder_intent(
    line: str,
    route: dict[str, Any],
    groups: dict[str, list[str]],
) -> dict[str, Any]:
    """只对台词中毫无歧义的功能词做硬校验，防止 LLM 退回泛化目录。"""
    text = re.sub(r"\s+", "", str(line or ""))
    preferred = ""
    if (
        any(word in text for word in ("牙缝", "边角", "后槽牙"))
        and any(word in text for word in ("照顾", "清理", "清洁", "处理"))
    ):
        preferred = "牙面牙缝特写"
    elif any(phrase in text for phrase in ("饭后或者刷牙后", "饭后或刷牙后")):
        preferred = "牙刷使用"
    elif any(word in text for word in ("自动降震", "降震缓冲", "感应缓冲", "软硬识别", "碰到牙龈")):
        preferred = "软硬物"
    elif any(word in text for word in ("五档", "档位", "低档", "高档", "力度可调")):
        preferred = "调节档位"
    elif "普通牙刷" in text:
        preferred = "普通牙刷使用"
    elif (
        "清牙器" in text
        and any(word in text for word in ("用清牙器", "使用清牙器", "贴着牙", "贴在牙"))
        and any(word in text for word in ("清洁", "清理", "护理", "移动"))
    ):
        preferred = "牙面牙缝特写"
    elif "吐水" in text or "漱口" in text:
        preferred = "使用吐水展示"
    elif (
        "一体防水" in text
        or "防水机身" in text
        or ("用完" in text and any(word in text for word in ("冲", "洗", "干净")))
    ):
        preferred = "使用后展示"
    elif any(word in text for word in ("替换头", "清洁头", "尖头", "平头")):
        preferred = "清洁头"
    elif any(word in text for word in ("小镜子", "口腔镜")):
        preferred = "小镜子"
    elif "水花" in text and "超声波水花" in groups:
        preferred = "超声波水花"
    elif any(word in text for word in ("超声波", "高频", "震频", "振频")):
        preferred = "超声波气泡"
    elif "工厂" in text and "工厂镜头" in groups:
        preferred = "工厂镜头"

    resolved = _resolve_folder_group(preferred, groups) if preferred else None
    fallback_reason = ""
    # 新素材库可能暂时没有专门的“调节档位”目录。此时宁可展示机身
    # 按键/指示区域的产品近景，也不能错误回退到气泡、水花等原理画面。
    if preferred == "调节档位" and not resolved:
        for alias in ("档位调节", "五档调节", "五档力度调节"):
            resolved = _resolve_folder_group(alias, groups)
            if resolved:
                break
    if preferred == "调节档位" and not resolved:
        for fallback in ("单独清牙器动态展示", "人物使用+单独产品展示"):
            resolved = _resolve_folder_group(fallback, groups)
            if resolved:
                fallback_reason = "素材库暂无档位调节专用目录，改用清牙器产品近景"
                break
    if not resolved or route.get("family") == resolved[0]:
        return route
    original = route.get("family", "")
    updated = dict(route)
    updated["family"], updated["folders"] = resolved
    previous_alternates = list(updated.get("alternates", []))
    old_resolved = _resolve_folder_group(str(original), groups)
    if old_resolved and old_resolved[0] != resolved[0]:
        previous_alternates.insert(0, old_resolved)
    updated["alternates"] = previous_alternates[:2]
    correction = fallback_reason or f"明确功能词强校验为“{resolved[0]}”"
    updated["reason"] = f"{correction}；LLM原判断：{updated.get('reason', '')}"
    return updated


def _duration_margin(required: float) -> float:
    """给最终 TTS 时间线留出小幅浮动，避免渲染时才发现素材短几帧。"""
    required = max(0.1, float(required or 0))
    return matching_scoring.duration_minimum(required) - required


def _sort_materials_by_duration_fit(
    materials: list[dict[str, Any]],
    required: float,
    *,
    preferred_material_id: int = 0,
) -> None:
    """在同文件夹候选中，优先选能覆盖配音秒数且时长最接近的素材。"""
    minimum = matching_scoring.duration_minimum(required)

    def sort_key(material: dict[str, Any]) -> tuple[int, float, float]:
        prefer = 0 if preferred_material_id and int(material["id"]) == preferred_material_id else 1
        duration = _available_material_duration(material)
        fit_rank, fit_value = matching_scoring.duration_fit_sort_key(duration, required)
        return (prefer, fit_rank, fit_value)

    materials.sort(key=sort_key)


def _pick_duration_fit_material(
    eligible: list[dict[str, Any]],
    required: float,
    *,
    preferred_material_id: int = 0,
    rng: random.Random | None = None,
) -> dict[str, Any] | None:
    """在时长足够的候选中选取素材；有随机源时在同等贴合档位内随机。"""
    if not eligible:
        return None
    _sort_materials_by_duration_fit(
        eligible,
        required,
        preferred_material_id=preferred_material_id,
    )
    if rng is None:
        return eligible[0]
    tiers: dict[int, list[dict[str, Any]]] = {}
    for material in eligible:
        duration = _available_material_duration(material)
        fit_rank, _ = matching_scoring.duration_fit_sort_key(duration, required)
        tiers.setdefault(fit_rank, []).append(material)
    best_rank = min(tiers)
    # 同一贴合档位内全部参与随机，避免编号靠前的素材长期垄断结果。
    pool = tiers[best_rank][: min(50, len(tiers[best_rank]))]
    return rng.choice(pool)


def _material_identity(material: dict[str, Any]) -> str:
    return os.path.normcase(str(material.get("source_path") or material.get("path") or material.get("id")))


def _material_source_exists(material: dict[str, Any]) -> bool:
    source = str(material.get("source_path") or material.get("path") or "").strip()
    return bool(source) and os.path.isfile(source)


def _pick_folder_materials(
    route: dict[str, Any],
    materials_by_folder: dict[str, list[dict[str, Any]]],
    required: float,
    used_ids: set[int],
    used_sources: set[str],
    candidate_count: int,
    *,
    rng: random.Random | None = None,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], str]:
    minimum = matching_scoring.duration_minimum(required)
    route_groups = [(route["family"], route["folders"]), *route.get("alternates", [])]
    all_candidates: list[tuple[str, dict[str, Any]]] = []
    preferred_material_id = int(route.get("preferred_material_id") or 0)
    for family, folders in route_groups:
        pool: list[dict[str, Any]] = []
        for folder in folders:
            pool.extend(materials_by_folder.get(folder, []))
        eligible = [
            material for material in pool
            if _available_material_duration(material) + 0.02 >= minimum
            and _material_source_exists(material)
            and int(material["id"]) not in used_ids
            and _material_identity(material) not in used_sources
        ]
        _sort_materials_by_duration_fit(
            eligible,
            required,
            preferred_material_id=preferred_material_id,
        )
        all_candidates.extend((family, material) for material in eligible)
        if eligible:
            # Primary folder always wins. Alternates are considered only when
            # the primary has no unused clip long enough.
            picked = _pick_duration_fit_material(
                eligible,
                required,
                preferred_material_id=preferred_material_id,
                rng=rng,
            )
            selected = picked or eligible[0]
            selected_family = family
            break
    else:
        return None, [], (
            f"“{route['family']}”及其备选文件夹没有未使用且时长至少 "
            f"{minimum:.2f} 秒的素材"
        )

    # UI 备选仍严格限制为语义路由允许、时长足够且未使用的素材。
    unique: list[dict[str, Any]] = []
    seen: set[int] = set()
    ordered = [(selected_family, selected), *all_candidates]
    for family, material in ordered:
        material_id = int(material["id"])
        if material_id in seen:
            continue
        seen.add(material_id)
        material_duration = _available_material_duration(material)
        enriched = {
            **material,
            "_match_meta": {
                "score": float(route.get("confidence") or 0) * 100,
                "reason": (
                    f"文件夹路由：{route.get('reason')}; "
                    f"时长 {material_duration:.2f}s 贴合配音 {required:.2f}s"
                ),
                "score_breakdown": {
                    "folder_route": route["family"],
                    "selected_family": family,
                    "required_duration": round(required, 3),
                    "minimum_duration": round(minimum, 3),
                    "duration_fit": round(
                        matching_scoring.duration_fit_score(material_duration, required), 3
                    ),
                },
            },
        }
        unique.append(_candidate_from_material(enriched, "llm_folder_duration", clip_start=0.0))
        if len(unique) >= candidate_count:
            break
    return selected, unique, ""


def _pick_multi_visual_materials(
    route: dict[str, Any],
    materials_by_folder: dict[str, list[dict[str, Any]]],
    required: float,
    used_ids: set[int],
    used_sources: set[str],
    candidate_count: int,
    *,
    rng: random.Random | None = None,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], list[int], str]:
    """单条素材不够长时，用同语义的不重复短片完整覆盖一句台词。"""
    route_groups = [(route["family"], route["folders"]), *route.get("alternates", [])]
    for family, folders in route_groups:
        pool: list[dict[str, Any]] = []
        seen_pool: set[int] = set()
        for folder in folders:
            for material in materials_by_folder.get(folder, []):
                material_id = int(material["id"])
                identity = _material_identity(material)
                if (
                    material_id in seen_pool
                    or material_id in used_ids
                    or identity in used_sources
                    or not _material_source_exists(material)
                ):
                    continue
                seen_pool.add(material_id)
                pool.append(material)
        if len(pool) < 2:
            continue

        max_count = min(6, len(pool), max(2, int(required // 1.0)))
        for count in range(2, max_count + 1):
            piece_duration = required / count
            minimum_piece = matching_scoring.duration_minimum(piece_duration)
            eligible = [
                material for material in pool
                if _available_material_duration(material) + 0.02 >= minimum_piece
            ]
            if len(eligible) < count:
                continue
            eligible.sort(
                key=lambda material: abs(_available_material_duration(material) - piece_duration)
            )
            if rng is not None and len(eligible) > count:
                head = eligible[: min(len(eligible), max(12, count * 3))]
                chosen = rng.sample(head, count)
            else:
                chosen = eligible[:count]
            chosen.sort(key=lambda material: int(material["id"]))
            chosen_ids = [int(material["id"]) for material in chosen]

            ordered = [*chosen, *eligible]
            candidates: list[dict[str, Any]] = []
            seen_candidates: set[int] = set()
            for material in ordered:
                material_id = int(material["id"])
                if material_id in seen_candidates:
                    continue
                seen_candidates.add(material_id)
                enriched = {
                    **material,
                    "_match_meta": {
                        "score": float(route.get("confidence") or 0) * 100,
                        "reason": (
                            f"文件夹路由：{route.get('reason')}; 单条素材不足，"
                            f"使用 {count} 个画面覆盖 {required:.2f}s 完整台词"
                        ),
                        "score_breakdown": {
                            "folder_route": route["family"],
                            "selected_family": family,
                            "visual_count": count,
                            "piece_duration": round(piece_duration, 3),
                        },
                    },
                }
                candidates.append(_candidate_from_material(enriched, "multi_visual_duration", clip_start=0.0))
                if len(candidates) >= max(candidate_count, count):
                    break
            return chosen[0], candidates, chosen_ids, ""

    return None, [], [], (
        f"“{route['family']}”及其备选文件夹没有足够的不重复素材覆盖 {required:.2f} 秒完整台词"
    )


def _merge_adjacent_same_visual_segments(
    storyboard: dict[str, Any],
    routes: dict[int, dict[str, Any]],
    materials_by_folder: dict[str, list[dict[str, Any]]],
    max_duration: float = storyboard_service.MAX_SEGMENT_SECONDS,
) -> tuple[list[dict[str, Any]], dict[int, dict[str, Any]]]:
    """相邻台词属于同模块且同画面目录时共用一个完整镜头。"""
    source = list(storyboard.get("segments", []))
    if not source:
        return source, routes
    merged: list[dict[str, Any]] = []
    merged_routes: dict[int, dict[str, Any]] = {}

    for segment in source:
        segment_id = int(segment.get("id") or 0)
        route = routes[segment_id]
        current = dict(segment)
        current.setdefault("caption_parts", [{"line": current.get("line", "")}])
        if merged:
            previous = merged[-1]
            previous_id = int(previous.get("id") or 0)
            previous_route = merged_routes[previous_id]
            combined_duration = float(previous.get("duration") or 0) + float(current.get("duration") or 0)
            combined_chars = len(re.sub(
                r"[\s，,。！？!?；;：:]", "",
                str(previous.get("line") or "") + str(current.get("line") or ""),
            ))
            same_visual = (
                previous.get("module_id") == current.get("module_id")
                and previous_route.get("family") == route.get("family")
                and combined_chars <= storyboard_service.MAX_SEMANTIC_LINE_CHARS
            )
            pool: list[dict[str, Any]] = []
            if same_visual and combined_duration <= max_duration:
                for folder in previous_route.get("folders", []):
                    pool.extend(materials_by_folder.get(folder, []))
            has_long_clip = any(
                _available_material_duration(material) + 0.02
                >= combined_duration + _duration_margin(combined_duration)
                and _material_source_exists(material)
                for material in pool
            )
            if same_visual and has_long_clip:
                previous["line"] = str(previous.get("line") or "") + str(current.get("line") or "")
                previous["end"] = current.get("end", previous.get("end"))
                previous["duration"] = round(combined_duration, 3)
                previous.setdefault("caption_parts", []).extend(current.get("caption_parts") or [])
                previous.setdefault("original_segment_ids", [previous_id]).append(segment_id)
                continue
        merged.append(current)
        merged_routes[segment_id] = route

    storyboard["segments"] = merged
    script_modules.refresh_module_summary(storyboard)
    return merged, merged_routes


def folder_route_storyboard(
    storyboard: dict[str, Any],
    materials: list[dict[str, Any]],
    model_settings: dict[str, Any],
    candidate_count: int = 5,
    *,
    variant_seed: int | None = None,
) -> dict[str, Any]:
    """整句台词 → 真实文件夹 → 时长硬过滤 → 未使用素材随机选择。"""
    rng = random.Random(variant_seed) if variant_seed is not None else _RANDOM
    prior_selected_ids = {
        int(value)
        for segment in storyboard.get("segments", [])
        for value in [segment.get("selected_material_id"), *(segment.get("visual_material_ids") or [])]
        if int(value or 0)
    }
    if not llm.is_configured(model_settings):
        raise FolderRoutingError("文本 LLM 未配置，不能执行文件夹语义匹配")
    segments = storyboard.get("segments", [])
    if not segments or not materials:
        raise FolderRoutingError("没有可匹配的分镜或素材")

    performance = storyboard.setdefault("match_performance", {})
    match_started = time.perf_counter()
    prepare_started = time.perf_counter()
    prepared_module_materials = script_modules.prepare_materials(materials)
    partitioned = script_modules.partition_materials(prepared_module_materials)
    usable_materials = script_modules.flatten_partitioned_materials(partitioned)
    performance["material_prepare_seconds"] = round(time.perf_counter() - prepare_started, 3)
    module_mode = bool(usable_materials)
    director_meta = storyboard.get("director_analysis")
    if module_mode:
        if not director_meta:
            script_modules.resegment_storyboard(storyboard)
        storyboard["segments"] = storyboard_service.split_long_segments(
            storyboard.get("segments", []), max_sec=storyboard_service.MAX_SEGMENT_SECONDS,
        )
        segments = storyboard.get("segments", [])
        module_started = time.perf_counter()
        director_ready = bool(
            director_meta
            and all(str(segment.get("module_id") or "") for segment in segments)
        )
        if director_ready:
            module_routes = {
                int(segment.get("id") or 0): {
                    "module_id": str(segment.get("module_id") or ""),
                    "module_name": str(segment.get("module_name") or ""),
                    "confidence": float(segment.get("module_confidence") or 0.95),
                    "reason": str(segment.get("module_reason") or "编导分析"),
                }
                for segment in segments
                if int(segment.get("id") or 0)
            }
            script_modules.apply_modules(storyboard, module_routes)
            performance["module_cache"] = "director"
        else:
            try:
                module_routes = script_modules.classify_storyboard(storyboard, model_settings)
            except Exception as exc:
                raise FolderRoutingError(str(exc)) from exc
            script_modules.apply_modules(storyboard, module_routes)
        performance["module_seconds"] = round(time.perf_counter() - module_started, 3)
        groups = _folder_groups(usable_materials)
        groups_by_module = {
            module_id: _folder_groups(module_materials)
            for module_id, module_materials in partitioned.items()
        }
        empty_modules = [module_id for module_id, items in partitioned.items() if not items]
        # 当前目录确实没有某模块时，不再中断整次任务；该模块退回当前目录的
        # 全部语义文件夹，由 LLM 选择最接近的可用画面。
        for module_id in empty_modules:
            groups_by_module[module_id] = groups
        storyboard["module_pool_fallbacks"] = empty_modules
        route_started = time.perf_counter()
        routes = _validated_folder_routes(
            storyboard, groups, groups_by_module, model_settings,
        )
        performance["folder_seconds"] = round(time.perf_counter() - route_started, 3)
        active_materials = usable_materials
    else:
        # 即使目录名称完全无法识别，也保留六模块：每个模块都可从当前目录
        # 的全部真实文件夹中选择，避免“换一个素材根目录就无法工作”。
        if not director_meta:
            script_modules.resegment_storyboard(storyboard)
        storyboard["segments"] = storyboard_service.split_long_segments(
            storyboard.get("segments", []), max_sec=storyboard_service.MAX_SEGMENT_SECONDS,
        )
        segments = storyboard.get("segments", [])
        module_started = time.perf_counter()
        director_ready = bool(
            director_meta
            and all(str(segment.get("module_id") or "") for segment in segments)
        )
        if director_ready:
            module_routes = {
                int(segment.get("id") or 0): {
                    "module_id": str(segment.get("module_id") or ""),
                    "module_name": str(segment.get("module_name") or ""),
                    "confidence": float(segment.get("module_confidence") or 0.95),
                    "reason": str(segment.get("module_reason") or "编导分析"),
                }
                for segment in segments
                if int(segment.get("id") or 0)
            }
            script_modules.apply_modules(storyboard, module_routes)
            performance["module_cache"] = "director"
        else:
            try:
                module_routes = script_modules.classify_storyboard(storyboard, model_settings)
            except Exception as exc:
                raise FolderRoutingError(str(exc)) from exc
            script_modules.apply_modules(storyboard, module_routes)
        performance["module_seconds"] = round(time.perf_counter() - module_started, 3)
        groups = _folder_groups(materials)
        groups_by_module = {
            str(module["id"]): groups for module in script_modules.modules()
        }
        storyboard["module_pool_fallbacks"] = list(groups_by_module)
        route_started = time.perf_counter()
        routes = _validated_folder_routes(
            storyboard, groups, groups_by_module, model_settings,
        )
        performance["folder_seconds"] = round(time.perf_counter() - route_started, 3)
        active_materials = materials
        module_mode = True
    active_ids = {int(material["id"]) for material in active_materials}
    recent_history_ids = set(storage.list_recent_storyboard_material_ids(limit=8))
    recent_avoid_ids = (prior_selected_ids | recent_history_ids) & active_ids
    recent_avoid_sources = {
        _material_identity(material)
        for material in active_materials
        if int(material["id"]) in recent_avoid_ids
    }
    feedback_rows = [
        row for row in storage.list_match_feedback_details(limit=500)
        if int(row.get("accepted_material_id") or 0) in active_ids
    ]
    for segment in segments:
        segment_id = int(segment.get("id") or 0)
        routes[segment_id] = _apply_manual_preference(
            str(segment.get("line") or ""), routes[segment_id], groups, feedback_rows,
        )
    materials_by_folder = _folder_index(active_materials)
    # 自动分句以每个逗号为硬边界。即使相邻段路由到同类画面也不自动
    # 合并；只有用户在分镜页点击“与下合并”才改变台词结构。
    used_ids: set[int] = set()
    used_sources: set[str] = set()
    shortages: list[dict[str, Any]] = []

    for segment in segments:
        segment_id = int(segment.get("id") or 0)
        route = routes[segment_id]
        if not route.get("learned_preference"):
            route = _apply_director_folder_preference(segment, route, groups)
            route = _enforce_explicit_folder_intent(
                str(segment.get("line") or ""), route, groups,
            )
        if module_mode:
            allowed_families = groups_by_module.get(str(segment.get("module_id") or ""), {})
            if route.get("family") not in allowed_families and not route.get("learned_preference"):
                route = routes[segment_id]
        required = max(
            0.1,
            float(segment.get("duration") or 0),
            float(segment.get("end") or 0) - float(segment.get("start") or 0),
        )
        preferred_used_ids = used_ids | recent_avoid_ids
        preferred_used_sources = used_sources | recent_avoid_sources
        selected, candidates, warning = _pick_folder_materials(
            route,
            materials_by_folder,
            required,
            preferred_used_ids,
            preferred_used_sources,
            candidate_count,
            rng=rng,
        )
        visual_ids: list[int] = []
        if not selected:
            selected, candidates, visual_ids, warning = _pick_multi_visual_materials(
                route,
                materials_by_folder,
                required,
                preferred_used_ids,
                preferred_used_sources,
                candidate_count,
                rng=rng,
            )
        # 最近历史只是软避让；当前语义文件夹素材不足时允许回用历史，
        # 但同一条视频内的 used_ids/used_sources 仍然是硬去重。
        if not selected and recent_avoid_ids:
            selected, candidates, warning = _pick_folder_materials(
                route,
                materials_by_folder,
                required,
                used_ids,
                used_sources,
                candidate_count,
                rng=rng,
            )
            if not selected:
                selected, candidates, visual_ids, warning = _pick_multi_visual_materials(
                    route,
                    materials_by_folder,
                    required,
                    used_ids,
                    used_sources,
                    candidate_count,
                    rng=rng,
                )
        segment["folder_route"] = route["family"]
        segment["folder_alternates"] = [family for family, _ in route.get("alternates", [])]
        segment["folder_confidence"] = route.get("confidence", 0)
        segment["folder_reason"] = route.get("reason", "")
        segment["required_material_duration"] = round(required + _duration_margin(required), 3)
        segment["candidates"] = candidates
        segment.pop("selected_material_id", None)
        segment.pop("clip_start", None)
        segment.pop("visual_material_ids", None)
        if selected:
            selected_id = int(selected["id"])
            segment["selected_material_id"] = selected_id
            segment["selected_folder"] = str(selected.get("folder") or "")
            segment["clip_start"] = 0.0
            if len(visual_ids) > 1:
                segment["visual_material_ids"] = visual_ids
            segment.pop("match_warning", None)
            selected_materials = [
                item for item in active_materials
                if int(item["id"]) in (visual_ids or [selected_id])
            ]
            for item in selected_materials:
                used_ids.add(int(item["id"]))
                used_sources.add(_material_identity(item))
        else:
            segment["selected_folder"] = ""
            segment["match_warning"] = warning
            shortages.append({
                "segment_id": segment_id,
                "line": segment.get("line", ""),
                "folder": route["family"],
                "required_duration": segment["required_material_duration"],
                "message": warning,
            })

    storyboard["matching_report"] = {
        "mode": "six_module_folder_router" if module_mode else "llm_folder_router",
        "llm_ok": True,
        "model": str(model_settings.get("model") or ""),
        "module_count": 6 if module_mode else 0,
        "module_material_counts": {
            module_id: len(items) for module_id, items in partitioned.items()
        } if module_mode else {},
        "module_pool_fallbacks": storyboard.get("module_pool_fallbacks", []) if module_mode else [],
        "folder_family_count": len(groups),
        "material_count": len(active_materials),
        "matched": len(segments) - len(shortages),
        "total": len(segments),
        "duration_shortages": shortages,
        "rules": [
            "six_module_isolation" if module_mode else "folder_only",
            "folder_only",
            "duration_hard_filter",
            "no_material_reuse",
            "random_within_best_duration_tier",
            "avoid_recent_storyboards_when_possible",
        ],
    }
    performance["total_seconds"] = round(time.perf_counter() - match_started, 3)
    return storyboard


def rematch_single_segment(
    storyboard: dict[str, Any],
    materials: list[dict[str, Any]],
    segment_id: int,
    model_settings: dict[str, Any],
    *,
    folder: str = "",
    candidate_count: int = 20,
) -> dict[str, Any]:
    """只重匹配一个镜头；可由用户指定真实文件夹，不改动其他分镜。"""
    segment = next(
        (item for item in storyboard.get("segments", []) if int(item.get("id") or 0) == int(segment_id)),
        None,
    )
    if not segment:
        raise FolderRoutingError("指定的分镜不存在")

    if not segment.get("requirements"):
        requirements = line_requirements.build_line_requirements(
            [segment],
            str(storyboard.get("title") or ""),
            model_settings,
        )
        if requirements:
            requirement = line_requirements.enforce_specific_requirement(
                segment,
                str(storyboard.get("title") or ""),
                requirements[0],
            )
            segment["requirements"] = requirement
            segment["visual_tags"] = _unique(
                list(requirement.get("required_tags") or [])
                + list(requirement.get("preferred_tags") or [])
            )

    prepared = script_modules.prepare_materials(materials)
    partitioned = script_modules.partition_materials(prepared)
    usable = script_modules.flatten_partitioned_materials(partitioned)
    active_materials = usable or materials
    groups = _folder_groups(active_materials)
    module_id = str(segment.get("module_id") or "")
    module_materials = partitioned.get(module_id) or active_materials
    module_groups = _folder_groups(module_materials)

    requested_folder = str(folder or "").strip()
    if requested_folder:
        exact_materials = [
            item for item in active_materials
            if str(item.get("folder") or "").strip() == requested_folder
        ]
        if not exact_materials:
            raise FolderRoutingError(f"素材文件夹不存在或没有可用视频：{requested_folder}")
        route = {
            "family": _folder_family_name(requested_folder),
            "folders": [requested_folder],
            "alternates": [],
            "confidence": 1.0,
            "reason": "用户手动指定素材文件夹",
            "manual_folder": True,
        }
    else:
        if not llm.is_configured(model_settings):
            raise FolderRoutingError("文本 LLM 未配置，不能单独重新理解台词")
        one_storyboard = {**storyboard, "segments": [dict(segment)]}
        route = _validated_folder_routes(
            one_storyboard,
            groups,
            {module_id: module_groups},
            model_settings,
        )[int(segment_id)]
        route = _enforce_explicit_folder_intent(
            str(segment.get("line") or ""), route, module_groups,
        )
        active_ids = {int(item["id"]) for item in active_materials}
        feedback_rows = [
            row for row in storage.list_match_feedback_details(limit=500)
            if int(row.get("accepted_material_id") or 0) in active_ids
        ]
        route = _apply_manual_preference(
            str(segment.get("line") or ""), route, groups, feedback_rows,
        )

    other_selected_ids = {
        int(item.get("selected_material_id") or 0)
        for item in storyboard.get("segments", [])
        if int(item.get("id") or 0) != int(segment_id) and item.get("selected_material_id")
    }
    previous_id = int(segment.get("selected_material_id") or 0)
    used_ids = set(other_selected_ids)
    if previous_id:
        used_ids.add(previous_id)
    used_sources = {
        _material_identity(item)
        for item in active_materials
        if int(item.get("id") or 0) in used_ids
    }
    required = max(
        0.1,
        float(segment.get("duration") or 0),
        float(segment.get("end") or 0) - float(segment.get("start") or 0),
    )
    materials_by_folder = _folder_index(active_materials)
    selected, candidates, warning = _pick_folder_materials(
        route, materials_by_folder, required, used_ids, used_sources, candidate_count, rng=_RANDOM,
    )
    if not selected and previous_id:
        used_ids.discard(previous_id)
        previous = next((item for item in active_materials if int(item["id"]) == previous_id), None)
        if previous:
            used_sources.discard(_material_identity(previous))
        selected, candidates, warning = _pick_folder_materials(
            route, materials_by_folder, required, used_ids, used_sources, candidate_count, rng=_RANDOM,
        )
    visual_ids: list[int] = []
    if not selected:
        selected, candidates, visual_ids, warning = _pick_multi_visual_materials(
            route, materials_by_folder, required, used_ids, used_sources, candidate_count, rng=_RANDOM,
        )
    if not selected:
        raise FolderRoutingError(warning or "该文件夹没有时长足够的素材")

    selected_id = int(selected["id"])
    segment["selected_material_id"] = selected_id
    segment["selected_folder"] = str(selected.get("folder") or "")
    segment["folder_route"] = route["family"]
    segment["folder_alternates"] = []
    segment["folder_confidence"] = route.get("confidence", 0)
    segment["folder_reason"] = route.get("reason", "")
    segment["required_material_duration"] = round(required + _duration_margin(required), 3)
    segment["candidates"] = candidates
    segment["clip_start"] = 0.0
    segment.pop("clip_end", None)
    segment.pop("visual_material_ids", None)
    if len(visual_ids) > 1:
        segment["visual_material_ids"] = visual_ids
    segment.pop("match_warning", None)
    try:
        from . import continuity
        continuity.apply_action_trim_to_segment(segment, selected)
    except Exception:
        pass
    return segment


def match_storyboard(
    storyboard: dict[str, Any],
    materials: list[dict[str, Any]],
    candidate_count: int = 5,
    *,
    variant_seed: int | None = None,
) -> dict[str, Any]:
    """主入口：整句台词只路由真实文件夹，再按时长和去重选择素材。"""
    from . import continuity
    from .settings import get_text_settings
    text_settings = get_text_settings()
    result = folder_route_storyboard(
        storyboard,
        materials,
        text_settings,
        candidate_count,
        variant_seed=variant_seed,
    )
    try:
        continuity.apply_action_analysis_to_storyboard(result)
    except Exception:
        pass
    return result


def _route_from_segment(
    segment: dict[str, Any],
    groups: dict[str, list[str]],
) -> dict[str, Any] | None:
    family = str(segment.get("folder_route") or "").strip()
    if not family:
        return None
    folders = list(groups.get(family, []))
    selected_folder = str(segment.get("selected_folder") or "").strip()
    if selected_folder:
        if selected_folder not in folders:
            folders.insert(0, selected_folder)
    elif not folders:
        return None
    alternates: list[tuple[str, list[str]]] = []
    for alt_family in segment.get("folder_alternates") or []:
        alt_name = str(alt_family or "").strip()
        if not alt_name:
            continue
        alt_folders = list(groups.get(alt_name, []))
        if alt_folders:
            alternates.append((alt_name, alt_folders))
    return {
        "family": family,
        "folders": folders,
        "alternates": alternates,
        "confidence": float(segment.get("folder_confidence") or 0),
        "reason": str(segment.get("folder_reason") or "沿用已有文件夹路由"),
    }


def rematch_materials_only(
    storyboard: dict[str, Any],
    materials: list[dict[str, Any]],
    *,
    variant_seed: int | None = None,
    candidate_count: int = 5,
) -> dict[str, Any]:
    """保留文件夹语义路由，仅重新挑选素材（用于同文案多版本）。"""
    segments = storyboard.get("segments", [])
    if not segments or not materials:
        return storyboard

    prepared = script_modules.prepare_materials(materials)
    partitioned = script_modules.partition_materials(prepared)
    active_materials = script_modules.flatten_partitioned_materials(partitioned) or materials
    groups = _folder_groups(active_materials)
    materials_by_folder = _folder_index(active_materials)
    rng = random.Random(variant_seed) if variant_seed is not None else _RANDOM
    used_ids: set[int] = set()
    used_sources: set[str] = set()
    shortages: list[dict[str, Any]] = []

    for segment in segments:
        route = _route_from_segment(segment, groups)
        if not route:
            shortages.append({
                "segment_id": int(segment.get("id") or 0),
                "line": segment.get("line", ""),
                "message": "缺少已保存的文件夹路由，无法生成随机版本",
            })
            continue
        required = max(
            0.1,
            float(segment.get("duration") or 0),
            float(segment.get("end") or 0) - float(segment.get("start") or 0),
        )
        segment.pop("selected_material_id", None)
        segment.pop("clip_start", None)
        segment.pop("candidates", None)
        segment.pop("match_warning", None)
        selected, candidates, warning = _pick_folder_materials(
            route,
            materials_by_folder,
            required,
            used_ids,
            used_sources,
            candidate_count,
            rng=rng,
        )
        visual_ids: list[int] = []
        if not selected:
            selected, candidates, visual_ids, warning = _pick_multi_visual_materials(
                route,
                materials_by_folder,
                required,
                used_ids,
                used_sources,
                candidate_count,
                rng=rng,
            )
        segment["candidates"] = candidates
        segment["required_material_duration"] = round(required + _duration_margin(required), 3)
        if selected:
            selected_id = int(selected["id"])
            segment["selected_material_id"] = selected_id
            segment["selected_folder"] = str(selected.get("folder") or "")
            segment["clip_start"] = 0.0
            segment.pop("visual_material_ids", None)
            if len(visual_ids) > 1:
                segment["visual_material_ids"] = visual_ids
            selected_materials = [
                item for item in active_materials
                if int(item["id"]) in (visual_ids or [selected_id])
            ]
            for item in selected_materials:
                used_ids.add(int(item["id"]))
                used_sources.add(_material_identity(item))
        else:
            segment["selected_folder"] = ""
            segment["match_warning"] = warning
            shortages.append({
                "segment_id": int(segment.get("id") or 0),
                "line": segment.get("line", ""),
                "folder": route["family"],
                "required_duration": segment["required_material_duration"],
                "message": warning,
            })

    report = dict(storyboard.get("matching_report") or {})
    report.update({
        "mode": "material_rematch",
        "variant_seed": variant_seed,
        "matched": len(segments) - len(shortages),
        "total": len(segments),
        "duration_shortages": shortages,
    })
    storyboard["matching_report"] = report
    return storyboard
