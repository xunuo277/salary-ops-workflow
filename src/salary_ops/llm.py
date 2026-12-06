"""最小 OpenAI 兼容客户端：一个 POST、一次 JSON 解析，不引第三方 SDK。

为什么手写而不装 ``openai`` / ``langchain``：
    归因是**可选增强**，CI 里不需要真的调模型（30 秒内跑完、不依赖外网凭据）。
    传输层越薄越好——一个 POST + 一次解析就够，而且不把仓库绑死在某家 SDK 的
    版本节奏上。任何兼容 ``/chat/completions`` 的服务都能接。

配置全部走环境变量，缺任意一项就视为"不可用"，由调用方降级为规则候选：

    SALARY_OPS_LLM_BASE_URL   https://api.openai.com/v1（也可直接给 .../chat/completions）
    SALARY_OPS_LLM_API_KEY    xxx
    SALARY_OPS_LLM_MODEL      gpt-4o-mini / doubao-... / qwen-...
    SALARY_OPS_LLM_TEMPERATURE  可选，默认 0.1
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Dict, List, Sequence

ENV_BASE_URL = "SALARY_OPS_LLM_BASE_URL"
ENV_API_KEY = "SALARY_OPS_LLM_API_KEY"
ENV_MODEL = "SALARY_OPS_LLM_MODEL"
ENV_TEMPERATURE = "SALARY_OPS_LLM_TEMPERATURE"


class LLMError(RuntimeError):
    """模型调用失败：网络、鉴权、或返回结构不符合预期。"""


@dataclass(frozen=True)
class LLMConfig:
    base_url: str
    api_key: str
    model: str
    temperature: float = 0.1
    max_tokens: int = 2000
    timeout: int = 60

    @classmethod
    def from_env(cls) -> "LLMConfig | None":
        """三项都配齐才算可用；缺任意一项返回 None，让调用方走降级路径。"""
        base_url = os.getenv(ENV_BASE_URL, "").strip()
        api_key = os.getenv(ENV_API_KEY, "").strip()
        model = os.getenv(ENV_MODEL, "").strip()
        if not (base_url and api_key and model):
            return None
        try:
            temperature = float(os.getenv(ENV_TEMPERATURE, "0.1"))
        except ValueError:
            temperature = 0.1
        return cls(base_url=base_url, api_key=api_key, model=model, temperature=temperature)

    @property
    def endpoint(self) -> str:
        # 允许 https://host/v1 与 https://host/v1/chat/completions 两种写法
        url = self.base_url.rstrip("/")
        return url if url.endswith("/chat/completions") else f"{url}/chat/completions"

    def describe(self) -> str:
        return f"{self.model} @ {self.base_url}"


def _extract_content(raw: str) -> str:
    """从响应体里取出正文。不同服务的 content 可能是 str 或 [{type:text,...}]。"""
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise LLMError(f"响应不是 JSON: {raw[:200]!r}") from exc

    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        raise LLMError(f"响应缺少 choices: {raw[:200]!r}")

    message = choices[0].get("message") or {}
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [p.get("text", "") for p in content if isinstance(p, dict)]
        text = "".join(parts)
        if text:
            return text
    raise LLMError(f"无法从响应中取出正文: {raw[:200]!r}")


def complete(messages: Sequence[Dict[str, str]], cfg: LLMConfig) -> str:
    """发一次对话补全请求，返回纯文本。失败一律抛 LLMError（不返回空串）。"""
    body = {
        "model": cfg.model,
        "messages": list(messages),
        "temperature": cfg.temperature,
        "max_tokens": cfg.max_tokens,
    }
    request = urllib.request.Request(
        cfg.endpoint,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {cfg.api_key}",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(request, timeout=cfg.timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise LLMError(f"HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise LLMError(f"网络不可达: {exc.reason}") from exc
    except TimeoutError as exc:  # pragma: no cover - 依赖真实超时
        raise LLMError("请求超时") from exc

    return _extract_content(raw)


def chat(system: str, user: str, cfg: LLMConfig) -> str:
    """单轮对话的便捷封装（两句消息，避免连续 Human 消息被部分服务拒绝）。"""
    return complete(
        [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        cfg,
    )


def available() -> bool:
    return LLMConfig.from_env() is not None


__all__: List[str] = [
    "ENV_BASE_URL",
    "ENV_API_KEY",
    "ENV_MODEL",
    "LLMConfig",
    "LLMError",
    "available",
    "chat",
    "complete",
]
