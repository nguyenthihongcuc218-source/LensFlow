"""向量检索服务：台词 → 素材的语义匹配引擎。

核心思路：
1. 把每个素材的标签拼接成描述文本，生成 embedding 存库
2. 匹配时对台词生成 embedding，与素材 embedding 做余弦相似度 Top-K
3. 可选标签预过滤，缩小检索范围

这样即使台词用词和标签不完全一致（如"洁牙器水流" vs "产品展示·水流特写"），
也能通过语义相似度匹配上，彻底解决字符串匹配的死板问题。
"""
from __future__ import annotations

from typing import Any

import requests

from . import settings as model_settings


class EmbeddingError(RuntimeError):
    """Embedding 生成异常。"""


def is_configured(emb_settings: dict[str, Any] | None) -> bool:
    if not emb_settings:
        return False
    return bool(
        emb_settings.get("base_url")
        and emb_settings.get("model")
        and emb_settings.get("api_key")
    )


def get_text_embedding(text: str, timeout: int = 30) -> list[float]:
    """调用 OpenAI 兼容的 /v1/embeddings 端点生成文本向量。"""
    emb_settings = model_settings.get_embedding_settings()
    if not is_configured(emb_settings):
        raise EmbeddingError(
            "Embedding 模型未配置。请在「模型接口」页配置 embedding 通道，"
            "或执行 `ollama pull bge-m3` 拉取本地中文向量模型。"
        )

    base_url = str(emb_settings.get("base_url") or "").rstrip("/")
    api_key = emb_settings.get("api_key")
    model = emb_settings.get("model")

    resp = requests.post(
        f"{base_url}/embeddings",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        json={"model": model, "input": text},
        timeout=timeout,
    )
    resp.raise_for_status()
    data = resp.json()
    embedding = data["data"][0]["embedding"]
    return [float(x) for x in embedding]


def get_text_embeddings_batch(texts: list[str], timeout: int = 60) -> list[list[float]]:
    """批量生成文本向量（减少 HTTP 往返）。"""
    emb_settings = model_settings.get_embedding_settings()
    if not is_configured(emb_settings):
        raise EmbeddingError(
            "Embedding 模型未配置。请在「模型接口」页配置 embedding 通道。"
        )

    base_url = str(emb_settings.get("base_url") or "").rstrip("/")
    api_key = emb_settings.get("api_key")
    model = emb_settings.get("model")

    resp = requests.post(
        f"{base_url}/embeddings",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        json={"model": model, "input": texts},
        timeout=timeout,
    )
    resp.raise_for_status()
    data = resp.json()
    # 按 index 排序确保顺序正确
    items = sorted(data["data"], key=lambda d: d.get("index", 0))
    return [[float(x) for x in item["embedding"]] for item in items]


def cosine_similarity(a: list[float], b: list[float]) -> float:
    """计算两个向量的余弦相似度，返回 [-1, 1]。"""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = sum(x * x for x in a) ** 0.5
    norm_b = sum(y * y for y in b) ** 0.5
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return dot / (norm_a * norm_b)


def material_to_text(material: dict[str, Any]) -> str:
    """把素材记录转为可 embedding 的描述文本。

    优先用标签拼接（语义最丰富），无标签时回退到文件名。
    """
    tags = material.get("tags") or []
    if isinstance(tags, str):
        tags = [t.strip() for t in tags.split("、，,") if t.strip()]

    folder = material.get("folder") or ""
    filename = material.get("filename") or ""
    vision_desc = str(material.get("vision_desc") or "").strip()
    vision_data = material.get("vision_data") or {}
    structured: list[str] = []
    if isinstance(vision_data, dict):
        for key in ("objects", "actions", "selling_points"):
            value = vision_data.get(key)
            if isinstance(value, list):
                structured.extend(str(item).strip() for item in value if str(item).strip())
        for key in ("scene", "shot_type"):
            if vision_data.get(key):
                structured.append(str(vision_data[key]).strip())

    if tags or vision_desc or structured:
        parts = []
        if vision_desc:
            parts.append(f"画面：{vision_desc}")
        if structured:
            parts.append(f"主体动作：{', '.join(dict.fromkeys(structured))}")
        if tags:
            parts.append(f"标签：{', '.join(tags)}")
        parts.append(f"分类：{folder}")
        return "。".join(parts) + "。"
    # 无标签时用文件名兜底（去掉扩展名）
    name = filename.rsplit(".", 1)[0] if "." in filename else filename
    return f"视频素材：{name}。分类：{folder}。"
