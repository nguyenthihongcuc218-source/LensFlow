from __future__ import annotations

import base64
import re
import threading
from typing import Any

import requests


_HTTP_LOCAL = threading.local()


def _http_session() -> requests.Session:
    """同一匹配任务复用 HTTPS 连接，避免两阶段请求重复握手。"""
    session = getattr(_HTTP_LOCAL, "session", None)
    if session is None:
        session = requests.Session()
        _HTTP_LOCAL.session = session
    return session


class LLMError(RuntimeError):
    """统一的模型调用异常。"""


def is_configured(model_settings: dict[str, Any] | None) -> bool:
    """判断某个通道（text / vision）是否填齐了可调用的必要字段。"""
    if not model_settings:
        return False
    return bool(
        model_settings.get("api_key")
        and model_settings.get("base_url")
        and model_settings.get("model")
    )


def chat(
    model_settings: dict[str, Any],
    messages: list[dict[str, Any]],
    *,
    temperature: float | None = None,
    max_tokens: int | None = None,
    timeout: int = 60,
) -> str:
    """统一的对话补全调用，返回 assistant 文本内容。

    按 ``provider`` 分发。目前所有厂商都走 OpenAI 兼容协议
    （``POST {base_url}/chat/completions`` + Bearer 鉴权），覆盖
    DeepSeek / Qwen / Kimi / SiliconFlow / Ollama / OpenAI 等。
    若要接 Claude / Gemini 原生格式，只需在 ``_HANDLERS`` 注册一个 handler。

    ``messages`` 直接透传，因此多模态消息（content 为 image_url 列表）也走这里，
    视觉打标签复用同一入口。
    """
    if not is_configured(model_settings):
        raise LLMError("模型未配置（缺少 base_url / api_key / model）")
    provider = str(model_settings.get("provider") or "openai_compatible")
    handler = _HANDLERS.get(provider, _openai_compatible_chat)
    return handler(
        model_settings,
        messages,
        temperature=temperature,
        max_tokens=max_tokens,
        timeout=timeout,
    )


def _openai_compatible_chat(
    model_settings: dict[str, Any],
    messages: list[dict[str, Any]],
    *,
    temperature: float | None,
    max_tokens: int | None,
    timeout: int,
) -> str:
    base_url = str(model_settings.get("base_url") or "").rstrip("/")
    api_key = model_settings.get("api_key")
    model = model_settings.get("model")

    body: dict[str, Any] = {"model": model, "messages": messages}
    # DeepSeek V4 enables thinking mode by default.  These calls are small,
    # structured extraction/reranking jobs, so long chain-of-thought output is
    # both slower and can consume the whole max_tokens budget before `content`
    # is produced.  Disable thinking for the production pipeline.
    base_url_lower = base_url.lower()
    model_lower = str(model or "").lower()
    if "api.deepseek.com" in base_url_lower or model_lower.startswith("deepseek-v4"):
        body["thinking"] = {"type": "disabled"}
    if temperature is None:
        temperature = model_settings.get("temperature")
    if temperature is not None:
        body["temperature"] = float(temperature)
    if max_tokens is not None:
        body["max_tokens"] = int(max_tokens)

    response = _http_session().post(
        f"{base_url}/chat/completions",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        json=body,
        timeout=timeout,
    )
    # Some OpenAI-compatible gateways expose their web UI at the root and the
    # API under /v1.  Retry there when the configured root returns HTML.
    content_type = str(response.headers.get("content-type") or "").lower()
    if (
        response.status_code == 200
        and "json" not in content_type
        and not base_url_lower.endswith("/v1")
    ):
        response = _http_session().post(
            f"{base_url}/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json=body,
            timeout=timeout,
        )
    response.raise_for_status()
    data = response.json()
    return str(data["choices"][0]["message"].get("content") or "")


def _ollama_chat(
    model_settings: dict[str, Any],
    messages: list[dict[str, Any]],
    *,
    temperature: float | None,
    max_tokens: int | None,
    timeout: int,
) -> str:
    """Ollama 原生 API，支持多模态图片输入。

    Ollama 的 OpenAI 兼容端点对 image_url 支持不完整，
    原生 /api/chat 端点用 images 字段传 base64 图片更可靠。
    """
    base_url = str(model_settings.get("base_url") or "").rstrip("/")
    # base_url 可能是 http://localhost:11434/v1，去掉 /v1 得到 http://localhost:11434
    if base_url.endswith("/v1"):
        base_url = base_url[:-3]
    model = model_settings.get("model")

    # 转换 messages：OpenAI image_url 格式 → Ollama images 格式
    ollama_messages: list[dict[str, Any]] = []
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, list):
            # 多模态消息：提取 text + images
            text_parts: list[str] = []
            images: list[str] = []
            for part in content:
                if part.get("type") == "text":
                    text_parts.append(part["text"])
                elif part.get("type") == "image_url":
                    url = part.get("image_url", {}).get("url", "")
                    # 去掉 data:image/jpeg;base64, 前缀
                    b64 = re.sub(r"^data:image/\w+;base64,", "", url)
                    images.append(b64)
            ollama_msg: dict[str, Any] = {
                "role": msg["role"],
                "content": "\n".join(text_parts),
            }
            if images:
                ollama_msg["images"] = images
            ollama_messages.append(ollama_msg)
        else:
            ollama_messages.append(msg)

    body: dict[str, Any] = {
        "model": model,
        "messages": ollama_messages,
        "stream": False,
    }
    options: dict[str, Any] = {}
    if temperature is None:
        temperature = model_settings.get("temperature")
    if temperature is not None:
        options["temperature"] = float(temperature)
    if max_tokens is not None:
        options["num_predict"] = int(max_tokens)
    if options:
        body["options"] = options

    response = _http_session().post(
        f"{base_url}/api/chat",
        headers={"Content-Type": "application/json"},
        json=body,
        timeout=timeout,
    )
    response.raise_for_status()
    return response.json().get("message", {}).get("content", "")


# provider -> handler。新增原生厂商时在这里注册即可，业务代码无需改动。
_HANDLERS: dict[str, Any] = {
    "openai_compatible": _openai_compatible_chat,
    "ollama": _ollama_chat,
}
