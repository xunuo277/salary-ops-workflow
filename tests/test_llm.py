"""传输层单测：请求构造、响应解析、错误映射。

不打真实网络（CI 不该依赖外网），用打桩的 ``urlopen`` 覆盖——它照样能证明
"发出去的请求长什么样"和"坏响应会被翻译成 LLMError 而不是静默返回空串"。
"""

import io
import json
import urllib.error

import pytest

from salary_ops import llm as llm_mod
from salary_ops.llm import LLMConfig, LLMError, complete


def make_config(**overrides):
    base = {"base_url": "https://api.example.com/v1", "api_key": "sk-test", "model": "m-1"}
    base.update(overrides)
    return LLMConfig(**base)


class FakeResponse:
    def __init__(self, payload):
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_endpoint_accepts_base_or_full_path():
    assert make_config().endpoint == "https://api.example.com/v1/chat/completions"
    assert (
        make_config(base_url="https://api.example.com/v1/chat/completions").endpoint
        == "https://api.example.com/v1/chat/completions"
    )
    assert make_config(base_url="https://api.example.com/v1/").endpoint.endswith("/chat/completions")


def test_from_env_requires_all_three(monkeypatch):
    for key in (llm_mod.ENV_BASE_URL, llm_mod.ENV_API_KEY, llm_mod.ENV_MODEL):
        monkeypatch.delenv(key, raising=False)
    assert LLMConfig.from_env() is None

    monkeypatch.setenv(llm_mod.ENV_BASE_URL, "https://api.example.com/v1")
    monkeypatch.setenv(llm_mod.ENV_MODEL, "m-1")
    # 缺 API KEY → 视为不可用，由调用方降级，而不是带着空 key 去请求
    assert LLMConfig.from_env() is None

    monkeypatch.setenv(llm_mod.ENV_API_KEY, "sk-test")
    cfg = LLMConfig.from_env()
    assert cfg is not None and cfg.model == "m-1"


def test_request_carries_auth_and_payload(monkeypatch):
    captured = {}

    def fake_urlopen(request, timeout=None):
        captured["url"] = request.full_url
        captured["auth"] = request.get_header("Authorization")
        captured["body"] = json.loads(request.data.decode("utf-8"))
        return FakeResponse({"choices": [{"message": {"content": "hello"}}]})

    monkeypatch.setattr(llm_mod.urllib.request, "urlopen", fake_urlopen)
    text = complete([{"role": "user", "content": "hi"}], make_config())

    assert text == "hello"
    assert captured["url"] == "https://api.example.com/v1/chat/completions"
    assert captured["auth"] == "Bearer sk-test"
    assert captured["body"]["model"] == "m-1"
    assert captured["body"]["messages"] == [{"role": "user", "content": "hi"}]


def test_list_style_content_is_joined(monkeypatch):
    monkeypatch.setattr(
        llm_mod.urllib.request,
        "urlopen",
        lambda request, timeout=None: FakeResponse(
            {"choices": [{"message": {"content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]}}]}
        ),
    )
    assert complete([{"role": "user", "content": "hi"}], make_config()) == "ab"


def test_http_error_becomes_llm_error(monkeypatch):
    def raise_http(request, timeout=None):
        raise urllib.error.HTTPError(
            request.full_url, 401, "Unauthorized", {}, io.BytesIO(b'{"error":"bad key"}')
        )

    monkeypatch.setattr(llm_mod.urllib.request, "urlopen", raise_http)
    with pytest.raises(LLMError, match="HTTP 401"):
        complete([{"role": "user", "content": "hi"}], make_config())


def test_malformed_response_becomes_llm_error(monkeypatch):
    monkeypatch.setattr(
        llm_mod.urllib.request,
        "urlopen",
        lambda request, timeout=None: FakeResponse({"unexpected": True}),
    )
    with pytest.raises(LLMError, match="choices"):
        complete([{"role": "user", "content": "hi"}], make_config())


def test_network_error_becomes_llm_error(monkeypatch):
    def raise_url(request, timeout=None):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(llm_mod.urllib.request, "urlopen", raise_url)
    with pytest.raises(LLMError, match="网络不可达"):
        complete([{"role": "user", "content": "hi"}], make_config())
