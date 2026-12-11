"""可解释的台词-素材评分。

当前采用文件夹规则优先：文件夹 45%、已有标签/描述 20%、文本语义 15%、
质量 10%、时长 8%，必选标签原文命中文件夹额外加 20 分，重复惩罚 5%，
人工确认额外加分。时长优先贴合配音所需秒数。
"""
from __future__ import annotations

import re
from functools import lru_cache
from typing import Any


_ALIAS_GROUPS: list[tuple[str, ...]] = [
    ("洁牙器", "清牙器", "家用清牙器", "超声波洁牙器"),
    ("冲牙器", "水牙线", "口腔冲洗器"),
    ("水花", "气泡", "气泡水花", "水流", "喷水", "喷射", "冲洗", "水柱", "脉冲", "高压", "超声波", "震动", "振动", "震动清洁", "清洁设计"),
    ("刷牙", "刷好几次", "刷几次", "每天刷牙", "一天刷牙", "普通牙刷", "普通牙刷使用", "牙刷使用", "刷牙使用", "刷牙动作", "牙齿清洁", "口腔清洁", "护牙"),
    ("牙缝", "牙面牙缝", "牙面牙缝特写", "牙面牙缝特写清洁脏物", "残渣", "食物残渣", "食物碎屑", "碎屑", "污渍", "牙渍", "牙垢", "牙菌斑", "脏东西", "塞牙", "刷不到"),
    ("档位", "模式", "调节", "按钮", "按键", "指示灯"),
    ("充电", "续航", "电量", "充电口", "充电线"),
    ("小巧", "便携", "手持", "口袋", "旅行", "出差", "收纳"),
    ("下单", "福利", "优惠", "直播间", "链接", "抢购", "促销", "CTA", "口播"),
    ("包装", "开箱", "配件", "套装"),
    ("人物", "真人", "达人", "出镜", "手持展示", "人物口播"),
    ("使用后", "效果", "对比", "干净", "清洁效果", "效果展示"),
    ("工厂", "工厂镜头", "源头工厂", "生产", "生产线", "品控", "质检"),
    ("软硬物", "软硬识别", "软硬物展示", "先硬后软", "先软后硬", "自动降震"),
    ("清洁头", "双清洁头", "洁牙头", "平头", "尖头"),
    ("小镜子", "口腔镜", "镜子"),
    ("配件", "套装", "一整套"),
]

_PRODUCT_CONFLICTS = {"冲牙器", "水牙线", "口腔冲洗器", "洁牙器", "清牙器", "电动牙刷"}


def duration_minimum(need: float) -> float:
    """配音所需秒数 + 小幅余量，避免渲染时素材短几帧。"""
    need = max(0.1, float(need or 0))
    return need + max(0.35, min(0.8, need * 0.1))


def duration_fit_score(duration: float, need: float) -> float:
    """时长贴合配音需求：够长且尽量接近所需秒数时得分最高。"""
    need = max(0.1, float(need or 0))
    duration = max(0.0, float(duration or 0))
    minimum = duration_minimum(need)
    if duration + 0.02 < minimum:
        return 0.0
    if duration < need:
        return 0.45 + 0.55 * (duration - minimum) / (need - minimum + 0.01)
    return min(1.0, 0.82 + 0.18 * (need / duration))


def duration_fit_sort_key(duration: float, need: float) -> tuple[float, float]:
    """排序键：优先满足配音秒数，其次选时长最接近的素材。"""
    need = max(0.1, float(need or 0))
    duration = max(0.0, float(duration or 0))
    minimum = duration_minimum(need)
    if duration + 0.02 < minimum:
        return (2.0, float("inf"))
    excess = max(0.0, duration - need)
    overrun = max(0.0, duration - need * 2.0) * 0.35
    return (0.0, excess + overrun)


@lru_cache(maxsize=32768)
def _norm_text(value: str) -> str:
    return re.sub(r"[\s\-_./\\，,。！？!?；;:：()（）]+", "", value).lower()


def _norm(value: Any) -> str:
    return _norm_text(str(value or ""))


def _list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    if value:
        return [str(value).strip()]
    return []


@lru_cache(maxsize=2048)
def _variants_cached(term: str) -> tuple[str, ...]:
    normalized = _norm(term)
    values = [term]
    for group in _ALIAS_GROUPS:
        group_norm = [_norm(item) for item in group]
        if any(item and (item == normalized or item in normalized) for item in group_norm):
            values.extend(group)
    return tuple(dict.fromkeys(item for item in values if str(item).strip()))


def _variants(term: str) -> list[str]:
    return list(_variants_cached(str(term or "")))


@lru_cache(maxsize=32768)
def _ngrams(text: str, size: int = 2) -> set[str]:
    clean = _norm(text)
    if len(clean) < size:
        return {clean} if clean else set()
    return {clean[index:index + size] for index in range(len(clean) - size + 1)}


def _query_overlap_score(query: str, haystack: str) -> float:
    raw_query = str(query or "")
    raw_parts = [
        _norm(part)
        for part in re.split(r"[、，,。！？!?；;:：\s]+", raw_query)
        if len(_norm(part)) >= 2
    ]
    query = _norm(raw_query)
    haystack = _norm(haystack)
    if not query or not haystack:
        return 0.0
    query_parts = raw_parts or [query]

    direct_hits = sum(1 for part in query_parts if part and part in haystack)
    direct_score = direct_hits / max(1, len(query_parts))

    grams = _ngrams(query)
    if not grams:
        return direct_score
    material_grams = _ngrams(haystack)
    gram_score = len(grams & material_grams) / max(1, len(grams))
    return max(direct_score, min(1.0, gram_score * 1.15))


def _metadata_terms(material: dict[str, Any]) -> list[str]:
    data = material.get("vision_data") or {}
    values: list[str] = []
    for key in ("objects", "actions", "selling_points", "avoid", "tags"):
        values.extend(_list(data.get(key)))
    for key in ("scene", "shot_type", "desc"):
        values.extend(_list(data.get(key)))
    values.extend(_list(material.get("tags")))
    values.extend(_list(material.get("human_tags")))
    values.extend(_list(material.get("vision_desc")))
    return list(dict.fromkeys(values))


def _material_features(material: dict[str, Any]) -> dict[str, Any]:
    """Cache normalized material text once for a complete matching request."""
    cached = material.get("_scoring_features")
    if isinstance(cached, dict):
        return cached

    folder_text = _norm(" ".join([
        str(material.get("folder") or ""),
        str(material.get("filename") or ""),
        str(material.get("path") or ""),
    ]))
    metadata_terms = _metadata_terms(material)
    metadata_text = _norm(" ".join(metadata_terms))
    features = {
        "folder_text": folder_text,
        "folder_name_text": _norm(material.get("folder") or ""),
        "metadata_text": metadata_text,
        "combined_text": _norm(" ".join([folder_text, metadata_text])),
        "quality_score": compute_quality(material),
        "duration": float(material.get("duration") or 0),
    }
    material["_scoring_features"] = features
    return features


def _coverage(needles: list[str], haystack: str) -> tuple[float, list[str]]:
    raw_needles = [item for item in needles if _norm(item)]
    if not raw_needles:
        return 0.5, []
    hits: list[str] = []
    for raw in raw_needles:
        variants = [_norm(item) for item in _variants(raw) if _norm(item)]
        if any(token in haystack for token in variants):
            hits.append(raw)
    return len(hits) / len(raw_needles), hits


def compute_quality(material: dict[str, Any]) -> float:
    stored = float(material.get("quality_score") or 0)
    if stored > 0:
        return min(1.0, stored)
    width = int(material.get("width") or 0)
    height = int(material.get("height") or 0)
    fps = float(material.get("fps") or 0)
    resolution = min(1.0, (width * height) / (1080 * 1920)) if width and height else 0.2
    orientation = 1.0 if height >= width and height else 0.5
    motion = 1.0 if fps >= 25 else 0.65
    return resolution * 0.55 + orientation * 0.25 + motion * 0.20


def score_material(
    requirement: dict[str, Any],
    material: dict[str, Any],
    *,
    semantic_score: float = 0.0,
    duplicate_penalty: float = 0.0,
    human_boost: float = 0.0,
) -> dict[str, Any]:
    required = _list(requirement.get("required_tags"))
    preferred = _list(requirement.get("preferred_tags"))
    avoid = _list(requirement.get("avoid_tags"))

    features = _material_features(material)
    folder_text = str(features["folder_text"])
    folder_name_text = str(features["folder_name_text"])
    metadata_text = str(features["metadata_text"])
    combined_text = str(features["combined_text"])

    folder_score, folder_hits = _coverage(required + preferred, folder_text)
    # 只有必选标签原文直接出现在文件夹名中才给高置信加分。
    # 不使用同义词扩展，避免“刷牙”等泛词给所有口腔素材抬分。
    required_folder_hits = [
        tag for tag in required
        if _norm(tag) and _norm(tag) in folder_name_text
    ]
    required_folder_bonus = 20.0 if required_folder_hits else 0.0
    _, required_combined_hits = _coverage(required, combined_text)
    required_score, required_hits = _coverage(required, metadata_text)
    preferred_score, preferred_hits = _coverage(preferred, metadata_text)
    metadata_score = required_score * 0.72 + preferred_score * 0.28
    query_score = _query_overlap_score(
        " ".join([
            str(requirement.get("visual_query") or ""),
            str(requirement.get("shot_type") or ""),
            str(requirement.get("emotion") or ""),
        ]),
        combined_text,
    )
    metadata_score = max(metadata_score, query_score * 0.45)

    avoid_hits = [tag for tag in avoid if _norm(tag) and _norm(tag) in metadata_text + folder_text]
    product_conflicts = [tag for tag in avoid_hits if tag in _PRODUCT_CONFLICTS]
    other_conflicts = [tag for tag in avoid_hits if tag not in _PRODUCT_CONFLICTS]
    hard_penalty = min(75.0, len(product_conflicts) * 55.0 + len(other_conflicts) * 18.0)

    quality_score = float(features["quality_score"])
    need = max(0.1, float(requirement.get("duration_target") or 3.0))
    duration = float(features["duration"])
    duration_score = duration_fit_score(duration, need)

    # 直接使用结构化词和文件夹文本重叠，不依赖独立向量模型。
    semantic = max(0.0, min(1.0, semantic_score))
    if semantic <= 0:
        semantic = max(query_score, required_score * 0.65 + preferred_score * 0.35)

    total = (
        folder_score * 45.0
        + metadata_score * 20.0
        + semantic * 15.0
        + quality_score * 10.0
        + duration_score * 8.0
        + required_folder_bonus
        - max(0.0, duplicate_penalty) * 5.0
        + max(0.0, human_boost)
        - hard_penalty
    )
    total = max(0.0, min(100.0, total))

    hit_terms = list(dict.fromkeys(required_hits + preferred_hits + folder_hits))
    missing_required = [tag for tag in required if tag not in required_combined_hits]
    reasons: list[str] = []
    if missing_required:
        reasons.append("缺少必需画面：" + "、".join(missing_required[:3]) + "，当前为兜底")
    elif hit_terms:
        reasons.append("命中" + "、".join(hit_terms[:4]))
    if required_folder_hits:
        reasons.append("必选文件夹命中：" + "、".join(required_folder_hits[:2]))
    if material.get("human_verified"):
        reasons.append("人工确认标签")
    if avoid_hits:
        reasons.append("冲突：" + "、".join(avoid_hits[:3]))
    if duration_score >= 0.82 and duration + 0.02 >= duration_minimum(need):
        reasons.append(f"时长 {duration:.1f}s 贴合配音 {need:.1f}s")
    elif duration + 0.02 < duration_minimum(need):
        reasons.append(f"时长 {duration:.1f}s 不足配音 {need:.1f}s")
    if not reasons:
        reasons.append("按画面语义和镜头质量排序")

    return {
        "score": round(total, 2),
        "reason": "；".join(reasons),
        "score_breakdown": {
            "folder": round(folder_score * 45.0, 2),
            "metadata": round(metadata_score * 20.0, 2),
            "semantic": round(semantic * 15.0, 2),
            "query_overlap": round(query_score * 10.0, 2),
            "quality": round(quality_score * 10.0, 2),
            "duration": round(duration_score * 8.0, 2),
            "required_folder_bonus": round(required_folder_bonus, 2),
            "duplicate_penalty": round(max(0.0, duplicate_penalty) * 5.0, 2),
            "human_boost": round(max(0.0, human_boost), 2),
            "avoid_penalty": round(hard_penalty, 2),
        },
    }
