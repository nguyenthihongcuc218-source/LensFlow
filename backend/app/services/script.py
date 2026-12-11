from __future__ import annotations

import re
from typing import Any

from . import llm


STRUCTURE_HINTS: dict[str, str] = {
    "带货种草": "痛点开头 → 产品引出 → 使用演示 → 效果证明 → 福利CTA",
    "测评讲解": "问题引入 → 问题解释 → 产品信息 → 实测过程 → 效果结论 → 购买建议",
    "直播引流": "强钩子 → 爆品展示 → 效果证明 → 使用场景 → 直播福利",
}

FALLBACK_SCRIPTS: dict[str, str] = {
    "带货种草": (
        "很多人都有这个困扰，普通方法处理起来费时间，效果还不稳定。"
        "这个产品的优势是操作简单，使用过程清楚，拍出来的画面也比较有说服力。"
        "实际看效果，对比会更直观。今天有活动，想入手可以去直播间看一下。"
    ),
    "测评讲解": (
        "这款产品到底值不值得入手，先看这几个细节。"
        "第一是使用起来是否方便，第二是效果能不能看得见，第三是日常维护会不会麻烦。"
        "实际测试下来，它的操作比较简单，画面效果也比较直观。"
        "适合想提升生活效率，又不想步骤太复杂的人。"
    ),
    "直播引流": (
        "今天很多人问的这款产品，重点看这几个地方。"
        "它的使用过程很直观，效果也比较容易拍出来。"
        "现在直播间有组合活动，想试试的可以先去看福利，再决定要不要入手。"
    ),
}


def extract_text(text: str) -> str:
    fenced = re.search(r"```\s*(.*?)\s*```", text, flags=re.S)
    if fenced:
        return fenced.group(1).strip()
    return text.strip()


def _build_generate_prompt(
    product_name: str, structure_template: str, platform: str, duration_seconds: int
) -> str:
    structure_hint = STRUCTURE_HINTS.get(structure_template, STRUCTURE_HINTS["带货种草"])
    return f"""你是短视频文案编剧。请为以下产品生成一段口播台词。

产品名称：{product_name}
发布平台：{platform}
视频时长：{duration_seconds} 秒
结构模板：{structure_template}
结构参考：{structure_hint}

要求：
1. 台词口语化，适合真人口播或AI配音。
2. 总字数控制在 {duration_seconds * 4} 字以内（按每秒4字估算）。
3. 按结构模板分段，每段对应一个画面类型。
4. 只输出纯台词文本，不要解释、不要分镜编号。
5. 不要输出 markdown 代码块。
"""


def _build_rewrite_prompt(
    source_text: str, structure_template: str, platform: str, duration_seconds: int
) -> str:
    structure_hint = STRUCTURE_HINTS.get(structure_template, STRUCTURE_HINTS["带货种草"])
    return f"""你是短视频文案编剧。下面是一段【原始台词】（可能来自成片转写或用户草稿，含口误/重复/口头语）。
请把它改写润色成一段更适合口播的 {platform} 短视频文案。

发布平台：{platform}
视频时长：{duration_seconds} 秒
结构模板：{structure_template}
结构参考：{structure_hint}

要求：
1. 保留原意和关键信息点，但表达更口语、更有节奏、更适合 {platform}。
2. 按结构参考重新组织，每段对应一个画面类型。
3. 总字数控制在 {duration_seconds * 4} 字以内（按每秒4字估算）。
4. 修正语病/口误/重复，去掉"呃、那个、然后、就是说"等口头语。
5. 只输出纯台词文本，不要解释、不要分镜编号、不要 markdown 代码块。

【原始台词】
{source_text}
"""


def generate_script(
    product_name: str,
    structure_template: str,
    platform: str,
    duration_seconds: int,
    model_settings: dict[str, Any],
    source_text: str = "",
) -> dict[str, Any]:
    """生成或改写口播文案。

    source_text 非空时进入「改写润色」模式（把 ASR 转写/用户草稿打磨成文案）；
    为空时按产品名凭空生成。未配置模型时：有原文则原样返回，否则回退模板。
    """
    source_text = (source_text or "").strip()
    is_rewrite = bool(source_text)
    fallback = FALLBACK_SCRIPTS.get(structure_template, FALLBACK_SCRIPTS["带货种草"])

    if not llm.is_configured(model_settings):
        if is_rewrite:
            return {"script": source_text, "source": "original", "product_name": product_name}
        return {"script": fallback, "source": "template", "product_name": product_name}

    if is_rewrite:
        prompt = _build_rewrite_prompt(source_text, structure_template, platform, duration_seconds)
    else:
        prompt = _build_generate_prompt(product_name, structure_template, platform, duration_seconds)

    try:
        content = llm.chat(
            model_settings,
            [
                {
                    "role": "system",
                    "content": "你是专业短视频文案编剧，只输出纯文本台词。",
                },
                {"role": "user", "content": prompt},
            ],
            temperature=float(model_settings.get("temperature", 0.7)),
            max_tokens=1024,
            timeout=60,
        )
        script = extract_text(content)
        if not script or len(script) < 10:
            script = source_text if is_rewrite else fallback
            source = "original" if is_rewrite else "template"
        else:
            source = "model"
        return {"script": script, "source": source, "product_name": product_name}
    except Exception:
        if is_rewrite:
            return {"script": source_text, "source": "original", "product_name": product_name}
        return {"script": fallback, "source": "template", "product_name": product_name}
