"""把口播台词转换为稳定、可检索的画面需求。

模型可以替换，但该模块输出的数据结构保持不变。匹配引擎只消费结构化字段，
不直接依赖某一家 LLM 的自然语言习惯。
"""
from __future__ import annotations

import json
import re
from typing import Any

from . import llm


SCALER_ALIASES = ("洁牙器", "清牙器", "家用清牙器", "超声波洁牙器")
IRRIGATOR_ALIASES = ("冲牙器", "水牙线", "口腔冲洗器")
TOOTHBRUSH_ALIASES = ("电动牙刷",)


_RULES: list[tuple[tuple[str, ...], dict[str, Any]]] = [
    (("源头工厂", "工厂直发", "工厂", "品控", "质检", "生产线"), {
        "required_tags": ["工厂镜头"], "preferred_tags": ["生产", "品控", "质检", "源头工厂"],
        "avoid_tags": ["人物口播", "使用后展示", "气泡水花"], "shot_type": "工厂中景", "emotion": "品牌背书",
    }),
    (("震动清洁", "震动清洁设计", "震动设计", "高频震动", "超声波震动", "超声波清洁", "声波震动", "声波清洁", "震出来", "震碎", "震动"), {
        "required_tags": ["气泡水花"],
        "preferred_tags": ["超声波水花效果", "超声波气泡效果", "水花", "气泡", "牙模", "清洁演示", "近景"],
        "avoid_tags": ["包装", "直播间展示产品", "人物口播", "单独产品展示"],
        "shot_type": "震动水花效果特写",
        "emotion": "功能证明",
    }),
    (("软硬识别", "软硬", "自动降震", "牙龈降震", "智能识别"), {
        "required_tags": ["软硬物"], "preferred_tags": ["软硬物展示", "先硬后软", "牙模", "功能演示"],
        "avoid_tags": ["包装", "气泡水花", "使用后展示"], "shot_type": "功能特写", "emotion": "功能证明",
    }),
    (("新手", "长辈", "老人", "轻松上手", "敏感牙齿"), {
        "required_tags": ["人物"], "preferred_tags": ["人物+产品展示", "使用过程", "调节档位", "低档", "真人展示"],
        "avoid_tags": ["包装", "气泡水花", "工厂镜头"], "shot_type": "人物近景", "emotion": "易用说明",
    }),
    (("双清洁头", "清洁头"), {
        "required_tags": ["清洁头"], "preferred_tags": ["双清洁头", "配件", "一整套展示"],
        "avoid_tags": ["气泡水花", "使用后展示", "工厂镜头"], "shot_type": "配件特写", "emotion": "套装价值",
    }),
    (("小镜子", "口腔镜"), {
        "required_tags": ["小镜子"], "preferred_tags": ["口腔镜", "配件", "一整套展示"],
        "avoid_tags": ["气泡水花", "使用后展示", "工厂镜头"], "shot_type": "配件特写", "emotion": "套装价值",
    }),
    (("配件配套", "全套配齐", "不用额外"), {
        "required_tags": ["配件"], "preferred_tags": ["清洁头", "小镜子", "一整套展示", "套装"],
        "avoid_tags": ["气泡水花", "使用后展示", "工厂镜头"], "shot_type": "配件特写", "emotion": "套装价值",
    }),
    (("牙缝", "残渣", "碎屑", "食物碎屑", "食物残渣", "污渍", "脏东西", "清不干净", "刷不到", "塞牙", "牙渍", "牙垢", "牙菌斑"), {
        "required_tags": ["牙面牙缝特写"],
        "preferred_tags": ["牙面牙缝特写清洁脏物", "牙缝特写", "食物残渣", "碎屑", "脏东西", "牙齿", "牙模", "污渍"],
        "avoid_tags": ["包装", "配件", "产品展示", "人物+产品展示", "人物开场", "直播间展示产品"],
        "shot_type": "牙缝脏东西特写",
        "emotion": "问题痛点",
    }),
    (("刷牙", "刷得", "刷好几次", "刷几次", "每天刷", "一天刷", "普通牙刷", "牙刷使用", "牙齿清洁", "口腔清洁", "护牙"), {
        "required_tags": ["普通牙刷使用"],
        "preferred_tags": ["刷牙使用", "刷牙动作", "普通牙刷", "痛点展示", "真人刷牙", "口腔清洁"],
        "avoid_tags": ["包装", "配件", "产品展示", "人物+产品展示", "单独产品展示", "直播间展示产品", "工厂镜头"],
        "shot_type": "刷牙动作近景",
        "emotion": "痛点铺垫",
    }),
    (("水花", "气泡", "冲洗", "水流", "喷水", "喷出来", "脉冲", "高压", "冲牙", "洗牙", "清洁设计"), {
        "required_tags": ["气泡水花"], "preferred_tags": ["水花", "气泡", "清洁演示", "牙模", "近景"],
        "avoid_tags": ["包装", "充电"], "shot_type": "效果特写", "emotion": "效果证明",
    }),
    (("档位", "模式", "调节", "按钮", "按键", "五档", "四档", "三档", "二档", "一档", "低档", "高档"), {
        "required_tags": ["按钮", "档位调节"], "preferred_tags": ["手指操作", "指示灯", "产品近景"],
        "avoid_tags": ["包装", "人物远景", "水龙头"], "shot_type": "操作特写", "emotion": "功能说明",
    }),
    (("充电", "续航", "电量", "一个月"), {
        "required_tags": ["充电"], "preferred_tags": ["充电线", "充电口", "电量", "产品近景"],
        "avoid_tags": ["水龙头", "包装", "牙模"], "shot_type": "产品特写", "emotion": "功能说明",
    }),
    (("小巧", "便携", "口袋", "出差", "旅行"), {
        "required_tags": ["产品展示"], "preferred_tags": ["手持展示", "便携", "收纳", "口袋"],
        "avoid_tags": ["牙模", "包装远景"], "shot_type": "手持近景", "emotion": "卖点展示",
    }),
    (("下单", "福利", "优惠", "直播间", "左下角", "带回家", "链接", "抢购", "粉丝"), {
        "required_tags": ["达人 CTA"], "preferred_tags": ["人物口播", "促销文字", "产品展示"],
        "avoid_tags": ["牙模", "纯效果镜头"], "shot_type": "人物中景", "emotion": "行动引导",
    }),
    (("包装", "开箱"), {
        "required_tags": ["包装展示"], "preferred_tags": ["开箱", "配件", "俯拍"],
        "avoid_tags": ["使用过程"], "shot_type": "产品近景", "emotion": "产品介绍",
    }),
    (("品牌", "正宗", "正品", "杂牌", "贴牌", "标识", "品牌出身"), {
        "required_tags": ["产品展示"], "preferred_tags": ["品牌标识", "机身标识", "产品特写", "工厂镜头"],
        "avoid_tags": ["使用后展示", "气泡水花"], "shot_type": "产品特写", "emotion": "品牌背书",
    }),
]


def _unique(values: list[Any]) -> list[str]:
    return list(dict.fromkeys(str(v).strip() for v in values if str(v).strip()))


def _has_specific_rule(line: str) -> bool:
    return any(any(keyword in line for keyword in keywords) for keywords, _ in _RULES)


def _product_avoid(title: str, line: str) -> list[str]:
    target = str(title or "").lower()
    line_text = str(line or "").lower()
    explicitly_compares_irrigator = any(alias in line_text for alias in IRRIGATOR_ALIASES)
    explicitly_compares_scaler = any(alias in line_text for alias in SCALER_ALIASES)
    if any(alias in target for alias in SCALER_ALIASES):
        avoid = list(TOOTHBRUSH_ALIASES)
        if not explicitly_compares_irrigator:
            avoid.extend(IRRIGATOR_ALIASES)
        return avoid
    if any(alias in target for alias in IRRIGATOR_ALIASES):
        avoid = list(TOOTHBRUSH_ALIASES)
        if not explicitly_compares_scaler:
            avoid.extend(SCALER_ALIASES)
        return avoid
    return []


def fallback_requirement(segment: dict[str, Any], title: str = "") -> dict[str, Any]:
    line = str(segment.get("line") or "").strip()
    result: dict[str, Any] = {
        "_source_line": line,
        "visual_query": line,
        "required_tags": [],
        "preferred_tags": [],
        "avoid_tags": _product_avoid(title, line),
        "shot_type": "产品近景",
        "emotion": str(segment.get("label") or segment.get("type") or "内容说明"),
        "duration_target": float(segment.get("duration") or 3.0),
    }
    matched_rule = False
    for keywords, values in _RULES:
        if any(keyword in line for keyword in keywords):
            is_primary = not matched_rule
            matched_rule = True
            for key, value in values.items():
                if isinstance(value, list):
                    # 一条镜头只能承载一个主意图；后续命中的 required 降为偏好，
                    # 避免“品牌+软硬识别+五档”生成互相矛盾的必选标签。
                    target_key = "preferred_tags" if key == "required_tags" and not is_primary else key
                    result[target_key] = _unique(list(result.get(target_key) or []) + value)
                elif is_primary:
                    result[key] = value
    target_text = f"{title} {line}"
    if any(alias in target_text for alias in SCALER_ALIASES):
        result["preferred_tags"] = _unique(
            list(result.get("preferred_tags") or [])
            + ["洁牙器", "清牙器"]
        )
    elif any(alias in target_text for alias in IRRIGATOR_ALIASES):
        result["preferred_tags"] = _unique(
            list(result.get("preferred_tags") or []) + ["冲牙器", "水牙线"]
        )
    if not result["required_tags"]:
        result["required_tags"] = _unique(list(segment.get("visual_tags") or [])[:2])
    if not matched_rule:
        result["preferred_tags"] = _unique(
            list(result.get("preferred_tags") or []) + list(segment.get("visual_tags") or [])[:2]
        )
    result["visual_query"] = "、".join(
        _unique([line, *result["required_tags"], *result["preferred_tags"], result["shot_type"]])
    )
    return result


def enforce_specific_requirement(
    segment: dict[str, Any],
    title: str,
    current: dict[str, Any] | None,
) -> dict[str, Any]:
    """Keep explicit line semantics from being replaced by generic LLM tags.

    A phrase such as "one button, five levels" must always keep the deterministic
    level/button requirement even if an earlier model pass labels it as generic
    product display.  Model tags are retained as preferences, never as the
    primary requirement for a line covered by a specific rule.
    """
    current = dict(current or {})
    line = str(segment.get("line") or "")
    if not _has_specific_rule(line):
        return current or fallback_requirement(segment, title)

    fallback = fallback_requirement(segment, title)
    current_required = list(current.get("required_tags") or [])
    current_preferred = list(current.get("preferred_tags") or [])
    merged = {**current}
    merged["_source_line"] = line
    merged["required_tags"] = list(fallback.get("required_tags") or [])
    merged["preferred_tags"] = _unique(
        list(fallback.get("preferred_tags") or [])
        + current_required
        + current_preferred
    )[:12]
    merged["avoid_tags"] = _unique(
        list(fallback.get("avoid_tags") or [])
        + list(current.get("avoid_tags") or [])
    )
    merged["shot_type"] = str(fallback.get("shot_type") or current.get("shot_type") or "")
    merged["emotion"] = str(fallback.get("emotion") or current.get("emotion") or "")
    merged["duration_target"] = float(
        current.get("duration_target") or fallback.get("duration_target") or 3.0
    )
    merged["visual_query"] = "、".join(
        _unique([
            line,
            *list(merged.get("required_tags") or []),
            *list(merged.get("preferred_tags") or []),
            str(merged.get("shot_type") or ""),
        ])
    )
    return merged


def _extract_array(content: str) -> list[dict[str, Any]]:
    fenced = re.search(r"```(?:json)?\s*(.*?)\s*```", content, flags=re.S | re.I)
    text = fenced.group(1) if fenced else content
    start, end = text.find("["), text.rfind("]")
    if start < 0 or end <= start:
        return []
    data = json.loads(text[start:end + 1])
    return data if isinstance(data, list) else []


def build_line_requirements(
    segments: list[dict[str, Any]],
    title: str,
    model_settings: dict[str, Any],
) -> list[dict[str, Any]]:
    """批量生成台词画面需求，模型失败时稳定回退到规则结果。"""
    fallbacks = [fallback_requirement(seg, title) for seg in segments]
    if not segments or not llm.is_configured(model_settings):
        return fallbacks

    compact = [
        {
            "line_id": int(seg.get("id") or index + 1),
            "text": str(seg.get("line") or ""),
            "duration_target": float(seg.get("duration") or 3.0),
            "role": str(seg.get("label") or seg.get("type") or ""),
        }
        for index, seg in enumerate(segments)
    ]
    prompt = f"""你是短视频画面需求分析器。产品是“{title}”。
把每句台词转换成可检索的画面需求。只输出 JSON 数组，每项字段必须是：
line_id, visual_query, required_tags, preferred_tags, avoid_tags, shot_type, emotion。
required_tags 只放画面必须出现的主体或动作；avoid_tags 用于防止串产品和明显错配。
不要把台词改写成广告文案，不要臆造素材库中一定存在的镜头。
输入：{json.dumps(compact, ensure_ascii=False)}"""
    try:
        content = llm.chat(
            model_settings,
            [
                {"role": "system", "content": "你只输出结构稳定、可解析的 JSON。"},
                {"role": "user", "content": prompt},
            ],
            temperature=0.1,
            max_tokens=2200,
            timeout=60,
        )
        parsed = _extract_array(content)
    except Exception:
        return fallbacks

    by_id = {int(item.get("line_id") or 0): item for item in parsed if isinstance(item, dict)}
    results: list[dict[str, Any]] = []
    for index, (seg, fallback) in enumerate(zip(segments, fallbacks), 1):
        item = by_id.get(int(seg.get("id") or index), {})
        merged = {**fallback}
        for key in ("visual_query", "shot_type", "emotion"):
            if item.get(key):
                merged[key] = str(item[key]).strip()
        model_required = item.get("required_tags")
        model_preferred = item.get("preferred_tags")
        line = str(seg.get("line") or "")
        if not _has_specific_rule(line) and isinstance(model_required, list):
            clean_required = _unique(model_required)
            if clean_required:
                merged["required_tags"] = clean_required[:3]
        if isinstance(model_preferred, list):
            merged["preferred_tags"] = _unique(
                list(fallback.get("preferred_tags") or []) + model_preferred
            )[:10]
        values = item.get("avoid_tags")
        if isinstance(values, list):
            merged["avoid_tags"] = _unique(list(fallback.get("avoid_tags") or []) + values)

        # 产品类别冲突是硬规则，不能被模型的近义词联想覆盖。
        product_avoid = _product_avoid(title, line)
        merged["avoid_tags"] = _unique(list(merged.get("avoid_tags") or []) + product_avoid)
        forbidden = set(product_avoid)
        for key in ("required_tags", "preferred_tags"):
            merged[key] = [value for value in _unique(list(merged.get(key) or [])) if value not in forbidden]
        results.append(merged)
    return results
