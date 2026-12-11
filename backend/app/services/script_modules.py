"""六部分脚本模板与固定素材池。

共享盘始终只读；配置、数据库和运行结果均位于本机项目目录。
"""
from __future__ import annotations

import json
import os
import re
from collections import OrderedDict
from functools import lru_cache
from pathlib import Path
from typing import Any

from . import llm, storage


PROJECT_ROOT = Path(__file__).resolve().parents[3]
CONFIG_PATH = PROJECT_ROOT / "configs" / "script_modules.json"
MODULE_CACHE_NAMESPACE = "module-routing-v3"
MODULE_LINE_CACHE_NAMESPACE = "module-line-routing-v1"
_PREPARED_CACHE_LIMIT = 4
_PREPARED_CACHE: OrderedDict[tuple[Any, ...], list[dict[str, Any]]] = OrderedDict()


@lru_cache(maxsize=1)
def load_config() -> dict[str, Any]:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def modules() -> list[dict[str, Any]]:
    return list(load_config().get("modules") or [])


def module_by_id(module_id: str) -> dict[str, Any] | None:
    return next((item for item in modules() if item.get("id") == module_id), None)


def resolve_material_root(value: str | None) -> str:
    """把桌面会话中的 Z: 映射转换为服务进程可访问的 UNC 路径。"""
    raw = str(value or "").strip()
    if not raw:
        return raw
    config = load_config()
    candidates = [str(config.get("material_root") or ""), *list(config.get("root_aliases") or [])]
    normalized = os.path.normcase(os.path.normpath(raw))
    if any(os.path.normcase(os.path.normpath(item)) == normalized for item in candidates if item):
        return str(config.get("material_root") or raw)
    return raw


def _relative_material_path(material: dict[str, Any]) -> str:
    root = str(material.get("root") or "")
    path = str(material.get("path") or "")
    if not root or not path:
        return ""
    try:
        relative = os.path.relpath(path, root)
    except ValueError:
        return ""
    return relative.replace("\\", "/").strip("/")


def _matches_prefix(relative: str, prefix: str) -> bool:
    rel = relative.casefold().strip("/")
    expected = str(prefix or "").replace("\\", "/").casefold().strip("/")
    return bool(expected) and (rel == expected or rel.startswith(expected + "/"))


DYNAMIC_MODULE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "M1": (
        "普通牙刷", "牙刷使用", "牙签", "牙线", "口臭", "难闻", "抠牙",
        "脏牙齿", "痛点", "清洁盲区", "牙缝残留", "抓眼球", "爆款开头",
        "测试开头", "剧情版口臭", "使用漱口开头",
    ),
    "M2": (
        "人物+产品", "人物➕产品", "人物展示产品", "产品展示", "包装盒",
        "单纯产品", "单独产品", "单独清牙器", "单独盒子", "开盖展示",
        "外形对比", "ai产品", "盒子动态", "盒子静态",
    ),
    "M3": (
        "安装清洁头", "使用后展示", "使用吐水", "吐脏水", "牙面牙缝",
        "干净牙", "刮出异物", "人物使用", "沉浸式使用", "多人使用",
        "洗牙镜头", "吐气好闻", "清理脏东西", "牙齿特写",
    ),
    "M4": (
        "调节档位", "档位", "超声波", "气泡水花", "水中牙模", "软硬物",
        "开机对比", "震频", "振频", "自动降震", "气泡", "水花",
    ),
    "M5": (
        "充电", "小镜子", "口腔镜", "清洁头", "数据线", "防水", "探照灯",
        "照明灯", "尖头", "平头", "一杯水", "扳手", "配件",
    ),
    "M6": (
        "工厂", "直播间", "进入直播", "一整套", "整套展示", "开箱展示",
        "品牌", "售后", "运费险", "活动价", "价格", "库存", "下单", "口播",
    ),
}


def _dynamic_material_module_id(material: dict[str, Any], relative: str) -> str:
    """对任意扫描根目录按真实文件夹语义归入六模块。"""
    folder = str(material.get("folder") or "")
    parent = relative.rsplit("/", 1)[0] if "/" in relative else relative
    text = re.sub(r"[\s_.·•\-]+", "", f"{parent}/{folder}").casefold()
    if not text or any(word in text for word in ("科普动画不用", "新建文件夹")):
        return ""

    scores: dict[str, int] = {module_id: 0 for module_id in DYNAMIC_MODULE_KEYWORDS}
    for module_id, keywords in DYNAMIC_MODULE_KEYWORDS.items():
        for keyword in keywords:
            normalized = re.sub(r"[\s_.·•\-]+", "", keyword).casefold()
            if normalized and normalized in text:
                scores[module_id] += max(2, len(normalized))

    # 解决容易混淆的目录：动作优先于配件名，结果优先于痛点泛词。
    if "安装清洁头" in text:
        scores["M3"] += 20
    if "吐气好闻" in text or "使用后" in text:
        scores["M3"] += 15
    if "难闻" in text or "口臭" in text:
        scores["M1"] += 15
    if "超声波" in text or "调节档位" in text or "软硬物" in text:
        scores["M4"] += 20

    best = max(scores, key=scores.get)
    return best if scores[best] > 0 else ""


def material_module_id(material: dict[str, Any]) -> str:
    relative = _relative_material_path(material)
    if not relative:
        return ""
    config = load_config()
    if any(_matches_prefix(relative, prefix) for prefix in config.get("excluded_prefixes") or []):
        return ""
    matches: list[str] = []
    for module in modules():
        if any(_matches_prefix(relative, prefix) for prefix in module.get("material_prefixes") or []):
            matches.append(str(module["id"]))
    # 配置必须互斥；发现重叠时宁可排除，避免跨模块污染。
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        return ""
    if config.get("strict_material_prefixes"):
        material_root = os.path.normcase(os.path.normpath(str(material.get("root") or "")))
        configured_roots = {
            os.path.normcase(os.path.normpath(str(value)))
            for value in [config.get("material_root"), *(config.get("root_aliases") or [])]
            if str(value or "").strip()
        }
        if material_root in configured_roots:
            # 主素材库严格以配置中的合法素材族为准；删掉的目录不能再被
            # 动态关键词重新加回。其他任意素材根仍保留自动 M1-M6 归类。
            return ""
    return _dynamic_material_module_id(material, relative)


def material_route_folder(material: dict[str, Any], module_id: str = "") -> str:
    """返回给 LLM 看的语义目录名，隐藏无意义的日期/批次层级。"""
    relative = _relative_material_path(material)
    module = module_by_id(module_id or material_module_id(material))
    if not relative or not module:
        return str(material.get("folder") or "")
    matching = [
        str(prefix).replace("\\", "/").strip("/")
        for prefix in module.get("material_prefixes") or []
        if _matches_prefix(relative, str(prefix))
    ]
    if not matching:
        return str(material.get("folder") or "")
    prefix = max(matching, key=lambda value: len(value.split("/")))
    collapsed = {
        str(value).replace("\\", "/").strip("/").casefold()
        for value in load_config().get("collapsed_route_prefixes") or []
    }
    if prefix.casefold() in collapsed:
        return prefix.split("/")[-1]
    if "/" in prefix:
        return prefix.split("/")[-1]
    parent_parts = relative.split("/")[:-1]
    prefix_parts = prefix.split("/")
    if len(parent_parts) > len(prefix_parts):
        return parent_parts[len(prefix_parts)]
    return prefix_parts[-1]


def prepare_materials(materials: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """复制可用素材并把 folder 替换为六模块内的语义路由目录。"""
    roots = tuple(sorted({str(item.get("root") or "") for item in materials}))
    newest = max((str(item.get("updated_at") or "") for item in materials), default="")
    max_id = max((int(item.get("id") or 0) for item in materials), default=0)
    cache_key = (roots, len(materials), newest, max_id, int(load_config().get("version") or 0))
    cached = _PREPARED_CACHE.get(cache_key)
    if cached is not None:
        _PREPARED_CACHE.move_to_end(cache_key)
        return cached

    prepared: list[dict[str, Any]] = []
    for material in materials:
        module_id = material_module_id(material)
        if not module_id:
            continue
        item = dict(material)
        item["source_folder"] = material.get("folder", "")
        item["folder"] = material_route_folder(material, module_id)
        item["script_module_id"] = module_id
        prepared.append(item)
    _PREPARED_CACHE[cache_key] = prepared
    _PREPARED_CACHE.move_to_end(cache_key)
    while len(_PREPARED_CACHE) > _PREPARED_CACHE_LIMIT:
        _PREPARED_CACHE.popitem(last=False)
    return prepared


def _is_shared_material(material: dict[str, Any]) -> bool:
    """指定目录可被所有脚本模块调用，但不改变其他目录的模块归属。"""
    shared_names = {
        re.sub(r"[\s_.·•\-]+", "", str(value or "")).casefold()
        for value in load_config().get("shared_folder_names") or []
        if str(value or "").strip()
    }
    if not shared_names:
        return False
    names = {
        re.sub(r"[\s_.·•\-]+", "", str(value or "")).casefold()
        for value in (material.get("folder"), material.get("source_folder"))
        if str(value or "").strip()
    }
    return bool(names & shared_names)


def partition_materials(materials: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    result = {str(module["id"]): [] for module in modules()}
    for material in materials:
        if _is_shared_material(material):
            for module_id in result:
                shared = dict(material)
                shared["script_module_id"] = module_id
                result[module_id].append(shared)
            continue
        module_id = material_module_id(material)
        if module_id:
            result[module_id].append(material)
    return result


def flatten_partitioned_materials(
    partitioned: dict[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """展平模块素材池，并去除公共目录在六个池中的重复项。"""
    unique: dict[tuple[str, str], dict[str, Any]] = {}
    for rows in partitioned.values():
        for material in rows:
            key = (str(material.get("id") or ""), str(material.get("path") or ""))
            unique.setdefault(key, material)
    return list(unique.values())


def _parse_json_array(content: str) -> list[dict[str, Any]]:
    fenced = re.search(r"```(?:json)?\s*(.*?)\s*```", content, flags=re.S)
    text = fenced.group(1) if fenced else content
    start, end = text.find("["), text.rfind("]")
    if start < 0 or end < start:
        return []
    try:
        data = json.loads(text[start : end + 1])
    except (ValueError, json.JSONDecodeError):
        return []
    return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []


def _module_prompt(
    storyboard: dict[str, Any],
    correction: str = "",
    target_ids: set[int] | None = None,
) -> str:
    definitions = []
    for module in modules():
        definitions.append(
            f"- {module['id']}｜{module['name']}｜{module['description']}｜"
            f"典型表达：{'；'.join(module.get('examples') or [])}"
        )
    segments = list(storyboard.get("segments", []))
    lines: list[str] = []
    for index, segment in enumerate(segments):
        segment_id = int(segment.get("id") or 0)
        if target_ids is not None and segment_id not in target_ids:
            continue
        previous = str(segments[index - 1].get("line") or "") if index > 0 else ""
        following = str(segments[index + 1].get("line") or "") if index + 1 < len(segments) else ""
        context = ""
        if target_ids is not None:
            context = f"｜上句：{previous or '无'}｜下句：{following or '无'}"
        lines.append(f"- 段{segment_id}：{segment.get('line', '')}{context}")
    correction_block = f"\n上次结果有误，必须修正：{correction}\n" if correction else ""
    return f"""请把短视频文案的每个台词段识别为固定的六个语义模块之一。模块身份与出现顺序无关，M6可以出现在开头，M1也可以出现在后面。

六个固定模块：
{chr(10).join(definitions)}

分类原则：
1. 看完整句意和上下文，不按段号或出现位置判断。
2. 痛点、普通牙刷局限、尴尬场景属于M1；引出扬子产品和人物推荐属于M2。
3. 安装、贴牙、移动、刮出异物、漱口和使用结果属于M3。
4. 震频原理、超声波、五档力度、软硬识别、牙龈降震属于M4。
5. 清洁头、小镜子、照明灯、充电、防水及配件便利属于M5。
6. 69元、整套活动、品牌工厂、售后、运费险和直播间引导属于M6。
7. 一句话混有多个卖点时，选择主画面最明确的模块，并在 reason 中说明。
{correction_block}
台词（只输出下面列出的目标段号）：
{chr(10).join(lines)}

输出JSON数组，每段恰好一项：
{{"segment_id":1,"module_id":"M1","confidence":0.95,"reason":"普通牙刷清洁盲区"}}
只输出JSON。"""


def _explicit_module(line: str) -> str:
    """对参考文案中无歧义的表达做结果校验，模糊句仍由 LLM 结合上下文判断。"""
    text = re.sub(r"\s+", "", str(line or ""))
    if (
        any(word in text for word in ("牙缝", "边角", "后槽牙"))
        and any(word in text for word in ("照顾", "清理", "清洁", "处理"))
    ):
        return "M3"
    if any(phrase in text for phrase in ("饭后或者刷牙后", "饭后或刷牙后")):
        # 这类转折句仍在描述日常刷牙场景；产品使用通常由下一句承接。
        return "M1"
    if any(word in text for word in ("69元", "69块", "直播间", "七天无理由", "7天无理由", "运费险", "下单", "活动价", "库存", "售后")):
        return "M6"
    if any(word in text for word in ("小镜子", "照明灯", "探照灯", "数据线", "充电", "两个清洁头", "双清洁头", "替换头", "防水机身")):
        return "M5"
    if any(word in text for word in ("五档", "档位", "自动降震", "感应缓冲", "软硬识别", "震频", "振频", "超声波")):
        return "M4"
    if any(word in text for word in ("安装清洁头", "装好清洁头", "轻轻贴住牙面", "轻贴牙面", "缓慢移动", "慢慢移动", "用完漱口", "吐脏水")):
        return "M3"
    if any(word in text for word in ("普通牙刷", "牙签", "牙线", "口臭", "难闻", "刷牙认真", "清洁盲区", "牙缝残留", "边角不舒服")):
        return "M1"
    return ""


MODULE_BOUNDARY_MARKERS = (
    "扬子这款", "扬子清牙器", "这款清牙器",
    "采用震动", "采用振动", "采用震频", "采用振频",
    "正确方法", "使用时", "清洁头轻", "先选清洁头", "装好清洁头",
    "五档力度", "一个按键",
    "两个清洁头", "双清洁头", "小镜子", "机身自带照明灯", "机身带照明灯", "机身防水",
    "现在直播间", "直播间现在", "还有七天无理由", "还支持七天无理由", "现在还有七天无理由",
    "扬子是老国货", "扬子老国货", "可以进直播间", "可以点击头像",
)


def _split_at_module_markers(text: str) -> list[str]:
    pieces = [text]
    for marker in MODULE_BOUNDARY_MARKERS:
        expanded: list[str] = []
        for piece in pieces:
            position = piece.find(marker)
            head_len = len(re.sub(r"[，,。！？!?；;：:\s]", "", piece[:position]))
            tail_len = len(re.sub(r"[，,。！？!?；;：:\s]", "", piece[position:]))
            if head_len >= 8 and tail_len >= 8:
                expanded.extend([piece[:position], piece[position:]])
            else:
                expanded.append(piece)
        pieces = expanded
    return [piece for piece in pieces if piece]


def resegment_storyboard(storyboard: dict[str, Any]) -> None:
    """按六模块语义边界重新分段，保持原文、字序和整段配音完全不变。"""
    original_segments = storyboard.get("segments", [])
    text = str(storyboard.get("_script_text") or storyboard.get("script_text") or "")
    if not text:
        text = "".join(str(segment.get("line") or "") for segment in original_segments)
    text = re.sub(r"\s+", "", text).strip()
    if not text:
        return

    sentences = [
        item for item in re.findall(r"[^，,。！？!?；;]+[，,。！？!?；;]?", text)
        if item
    ]
    # 六模块给逗号级分句分类；顿号内的并列成分仍保持同段。
    parts: list[str] = list(sentences)

    # 防止出现没有独立画面意义的碎片；短尾并回前句，短头并入后句。
    merged: list[str] = []
    for part in parts:
        content_len = len(re.sub(r"[，,。！？!?；;：:\s]", "", part))
        if content_len <= 4 and merged:
            merged[-1] += part
        else:
            merged.append(part)
    if len(merged) >= 2 and len(re.sub(r"\W", "", merged[0])) <= 4:
        merged[1] = merged[0] + merged[1]
        merged.pop(0)
    if len(merged) < 2:
        storyboard["_script_text"] = text
        return

    total_duration = float(storyboard.get("duration") or 0)
    if total_duration <= 0 and original_segments:
        total_duration = float(original_segments[-1].get("end") or 0)
    total_duration = max(float(len(merged)), total_duration or 40.0)
    weights = [max(1, len(re.sub(r"[\s，,。！？!?；;：:]", "", part))) for part in merged]
    total_weight = sum(weights)
    cursor = 0.0
    rebuilt: list[dict[str, Any]] = []
    for index, (part, weight) in enumerate(zip(merged, weights), 1):
        end = total_duration if index == len(merged) else cursor + total_duration * weight / total_weight
        rebuilt.append({
            "id": index,
            "label": f"语义镜头 {index}",
            "start": round(cursor, 2),
            "end": round(end, 2),
            "duration": round(end - cursor, 2),
            "line": part,
            "visual_tags": [],
            "requirements": {},
        })
        cursor = end
    storyboard["segments"] = rebuilt
    storyboard["_script_text"] = text


def classify_storyboard(
    storyboard: dict[str, Any], model_settings: dict[str, Any]
) -> dict[int, dict[str, Any]]:
    if not llm.is_configured(model_settings):
        raise RuntimeError("文本 LLM 未配置，无法自动识别 M1-M6")
    expected = {int(segment.get("id") or 0) for segment in storyboard.get("segments", [])}
    valid_ids = {str(module["id"]) for module in modules()}
    base_prompt = _module_prompt(storyboard)
    cache_key = storage.matching_cache_key({
        "provider": str(model_settings.get("provider") or ""),
        "base_url": str(model_settings.get("base_url") or "").rstrip("/"),
        "model": str(model_settings.get("model") or ""),
        "temperature": 0.1,
        "prompt": base_prompt,
    })

    def call(
        correction: str = "",
        target_ids: set[int] | None = None,
    ) -> tuple[list[dict[str, Any]], str]:
        prompt = (
            _module_prompt(storyboard, correction, target_ids)
            if correction or target_ids is not None
            else base_prompt
        )
        raw = llm.chat(
            model_settings,
            [
                {"role": "system", "content": "你是脚本六模块分类器，只输出严格JSON。"},
                {"role": "user", "content": prompt},
            ],
            temperature=0.1,
            max_tokens=3000,
            timeout=120,
        )
        return _parse_json_array(raw), raw

    def validate(
        items: list[dict[str, Any]],
        required_ids: set[int] | None = None,
    ) -> tuple[dict[int, dict[str, Any]], list[str]]:
        result: dict[int, dict[str, Any]] = {}
        errors: list[str] = []
        segment_by_id = {int(item.get("id") or 0): item for item in storyboard.get("segments", [])}
        for item in items:
            try:
                segment_id = int(item.get("segment_id") or 0)
            except (TypeError, ValueError):
                continue
            module_id = str(item.get("module_id") or "").upper()
            if segment_id not in expected or segment_id in result:
                continue
            if module_id not in valid_ids:
                errors.append(f"段{segment_id}模块无效：{module_id}")
                continue
            explicit = _explicit_module(str(segment_by_id[segment_id].get("line") or ""))
            if explicit:
                module_id = explicit
            try:
                confidence = float(item.get("confidence") or 0)
            except (TypeError, ValueError):
                confidence = 0.0
            module = module_by_id(module_id) or {}
            result[segment_id] = {
                "module_id": module_id,
                "module_name": module.get("name", ""),
                "confidence": max(0.0, min(1.0, confidence)),
                "reason": str(item.get("reason") or "整句语义分类"),
            }
        missing = sorted((required_ids if required_ids is not None else expected) - set(result))
        if missing:
            errors.append(f"缺少段号：{missing}")
        return result, errors

    def cache_rows(routes: dict[int, dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            {
                "segment_id": segment_id,
                "module_id": route["module_id"],
                "confidence": route.get("confidence", 0),
                "reason": route.get("reason", ""),
            }
            for segment_id, route in sorted(routes.items())
        ]

    cached_rows = storage.get_matching_cache(MODULE_CACHE_NAMESPACE, cache_key)
    if isinstance(cached_rows, list):
        cached_result, cached_errors = validate(cached_rows)
        if not cached_errors:
            storyboard.setdefault("match_performance", {})["module_cache"] = "hit"
            return cached_result

    segments = list(storyboard.get("segments", []))
    line_keys: dict[int, str] = {}
    for index, segment in enumerate(segments):
        segment_id = int(segment.get("id") or 0)
        line_keys[segment_id] = storage.matching_cache_key({
            "provider": str(model_settings.get("provider") or ""),
            "base_url": str(model_settings.get("base_url") or "").rstrip("/"),
            "model": str(model_settings.get("model") or ""),
            "config_version": int(load_config().get("version") or 0),
            "title": str(storyboard.get("title") or ""),
            "previous": str(segments[index - 1].get("line") or "") if index > 0 else "",
            "line": str(segment.get("line") or ""),
            "following": str(segments[index + 1].get("line") or "") if index + 1 < len(segments) else "",
        })
    cached_values = storage.get_matching_cache_many(
        MODULE_LINE_CACHE_NAMESPACE, list(line_keys.values()),
    )
    cached_items = [
        {**value, "segment_id": segment_id}
        for segment_id, key in line_keys.items()
        if isinstance((value := cached_values.get(key)), dict)
    ]
    cached_ids = {int(item["segment_id"]) for item in cached_items}
    cached_result, _ = validate(cached_items, cached_ids)
    pending = expected - set(cached_result)
    result = dict(cached_result)
    errors: list[str] = []
    raw = ""
    if pending:
        try:
            rows, raw = call(target_ids=None if pending == expected else pending)
        except Exception as exc:
            raise RuntimeError(f"六模块识别调用失败：{exc}") from exc
        fresh_result, errors = validate(rows, pending)
        result.update(fresh_result)
        if errors:
            unresolved = pending - set(fresh_result)
            rows, _ = call(
                "；".join(errors) + f"。上次输出：{raw[:1000]}",
                target_ids=unresolved,
            )
            retry_result, errors = validate(rows, unresolved)
            result.update(retry_result)
    if errors:
        raise RuntimeError("六模块识别输出无效：" + "；".join(errors))
    storage.save_matching_cache_many(
        MODULE_LINE_CACHE_NAMESPACE,
        {
            line_keys[segment_id]: cache_rows({segment_id: route})[0]
            for segment_id, route in result.items()
        },
    )
    storage.save_matching_cache(MODULE_CACHE_NAMESPACE, cache_key, cache_rows(result))
    performance = storyboard.setdefault("match_performance", {})
    performance["module_cache"] = "partial" if cached_result else "miss"
    performance["module_line_cache_hits"] = len(cached_result)
    performance["module_line_cache_misses"] = len(pending)
    return result


def apply_modules(storyboard: dict[str, Any], routes: dict[int, dict[str, Any]]) -> None:
    for segment in storyboard.get("segments", []):
        route = routes[int(segment.get("id") or 0)]
        segment["module_id"] = route["module_id"]
        segment["module_name"] = route["module_name"]
        segment["module_confidence"] = route["confidence"]
        segment["module_reason"] = route["reason"]
    refresh_module_summary(storyboard)


def refresh_module_summary(storyboard: dict[str, Any]) -> None:
    grouped: dict[str, list[dict[str, Any]]] = {str(module["id"]): [] for module in modules()}
    for segment in storyboard.get("segments", []):
        module_id = str(segment.get("module_id") or "")
        if module_id in grouped:
            grouped[module_id].append(segment)
    storyboard["script_modules"] = [
        {
            "module_id": str(module["id"]),
            "module_name": module["name"],
            "segment_ids": [item.get("id") for item in grouped[str(module["id"])]],
            "text": "".join(str(item.get("line") or "") for item in grouped[str(module["id"])]),
        }
        for module in modules()
    ]
