"""Gemini 답변 생성기 테스트. 실제 API는 부르지 않고 가짜 응답(MockTransport)으로 확인한다."""

from __future__ import annotations

import json
from dataclasses import replace

import httpx
import pytest

from app.config import Settings
from app.llm import GenerationError, GeminiGenerator, build_generator
from app.retriever import BM25Index, IndexedChunk


def _hits():
    index = BM25Index()
    index.rebuild([IndexedChunk(1, "d1", "a.pdf", 2, "수강 정정 기간은 3월 4일부터 3월 8일까지이다.")])
    return index.search("수강 정정", {"d1"}, top_k=1)


def _gemini(handler, model: str = "test-model") -> GeminiGenerator:
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return GeminiGenerator("test-key", model, "system prompt", client=client)


def _reply(*parts: dict) -> httpx.Response:
    return httpx.Response(200, json={"candidates": [{"content": {"role": "model", "parts": list(parts)}}]})


def test_gemini_sends_key_in_header_and_parses_reply():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["headers"] = request.headers
        seen["body"] = json.loads(request.read().decode())
        return _reply({"text": "3월 4일부터 3월 8일까지입니다. [1]"})

    out = _gemini(handler).generate("수강 정정 언제야", _hits())
    assert out.found and out.cited == [1] and "[" not in out.text
    assert seen["url"].endswith("/models/test-model:generateContent")
    assert "key=" not in seen["url"]  # 키가 주소에 남지 않는다
    assert seen["headers"]["x-goog-api-key"] == "test-key"
    assert seen["body"]["systemInstruction"]["parts"][0]["text"] == "system prompt"
    user_text = seen["body"]["contents"][0]["parts"][0]["text"]
    assert "[참고 자료]" in user_text and "a.pdf" in user_text and "수강 정정 언제야" in user_text


def test_gemini_skips_thought_parts():
    out = _gemini(lambda r: _reply({"text": "생각 중...", "thought": True}, {"text": "3월 4일부터입니다. [1]"})).generate(
        "질문", _hits())
    assert out.text == "3월 4일부터입니다."


def test_gemini_not_found_is_passed_through():
    out = _gemini(lambda r: _reply({"text": "NOT_FOUND"})).generate("기숙사 통금", _hits())
    assert out.found is False and out.text == ""


@pytest.mark.parametrize("response, message", [
    (httpx.Response(429, json={"error": {"status": "RESOURCE_EXHAUSTED"}}), "429"),
    (httpx.Response(200, json={"promptFeedback": {"blockReason": "SAFETY"}}), "SAFETY"),
    (httpx.Response(200, text="not json"), "해석"),
])
def test_gemini_errors_become_generation_error(response, message):
    with pytest.raises(GenerationError, match=message):
        _gemini(lambda r: response).generate("질문", _hits())


def test_gemini_requires_key():
    with pytest.raises(ValueError, match="GEMINI_API_KEY"):
        GeminiGenerator("", "m", "s")


def test_build_generator_selects_gemini():
    settings = replace(Settings(), llm_provider="gemini", gemini_api_key="k", gemini_model="m")
    gen = build_generator(settings)
    assert gen.name == "gemini" and gen.model == "m"


def test_gemini_sends_low_thinking_level_by_default():
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.read().decode())
        return _reply({"text": "[일반] 안녕하세요"})

    _gemini(handler).generate("안녕", [])
    assert seen["body"]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "low"}


def test_gemini_thinking_level_can_be_left_to_model():
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.read().decode())
        return _reply({"text": "[일반] 안녕하세요"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    GeminiGenerator("k", "m", "s", client=client, thinking_level=None).generate("안녕", [])
    assert "thinkingConfig" not in seen["body"]["generationConfig"]


def test_gemini_empty_answer_is_an_error_not_not_found():
    """생각에 토큰을 다 써서 답이 비면 '찾지 못함'으로 숨기지 않고 원인을 남긴다."""
    empty = httpx.Response(200, json={"candidates": [{"finishReason": "MAX_TOKENS",
                                                      "content": {"parts": [{"text": "...", "thought": True}]}}]})
    with pytest.raises(GenerationError, match="MAX_TOKENS"):
        _gemini(lambda r: empty).generate("안녕", [])


@pytest.mark.parametrize("text", ["**[일반]** 안녕하세요", "[일반]** 안녕하세요", "> [일반] 안녕하세요", "  [일반]안녕하세요"])
def test_decorated_general_tag_is_recognized(text):
    out = _gemini(lambda r: _reply({"text": text})).generate("안녕", [])
    assert out.mode == "general" and out.text == "안녕하세요"


def test_gemini_error_message_is_included():
    bad = httpx.Response(400, json={"error": {"message": "Invalid value at 'generation_config.thinking_config'"}})
    with pytest.raises(GenerationError, match="400.*thinking_config"):
        _gemini(lambda r: bad).generate("안녕", [])


def test_citations_removed_without_double_spaces():
    out = _gemini(lambda r: _reply({"text": "평점 기준은 충족합니다. [1] 반면 15학점이 필요합니다 [1].\n신청은 포털에서 합니다. [2]"})).generate(
        "질문", _hits() + _hits())
    assert out.text == "평점 기준은 충족합니다. 반면 15학점이 필요합니다.\n신청은 포털에서 합니다."


def test_markdown_is_turned_into_plain_text():
    text = ("복학 종류에 따라 서류가 다릅니다. [1]\n\n* **일반 복학**: 서류가 없습니다. [1]\n"
            "* **제대 복학**: 병적증명서 중 1개. [1]\n## 참고\n- __질병 복학__: 진단서. [1]")
    out = _gemini(lambda r: _reply({"text": text})).generate("질문", _hits())
    assert out.text == ("복학 종류에 따라 서류가 다릅니다.\n\n• 일반 복학: 서류가 없습니다.\n"
                        "• 제대 복학: 병적증명서 중 1개.\n참고\n• 질병 복학: 진단서.")
    assert "*" not in out.text and "#" not in out.text


@pytest.mark.parametrize("model, level, expected", [
    ("gemini-3.5-flash-lite", "low", {"thinkingLevel": "minimal"}),
    ("gemini-3.1-pro-preview", "low", {"thinkingLevel": "low"}),   # minimal을 지원하지 않는 모델
    ("gemini-2.5-flash", "low", {"thinkingLevel": "low"}),          # Flash라도 확인되지 않은 모델
    ("gemini-3.5-flash-lite", None, None),                          # 모델 기본값을 쓰도록 비워 둔 설정은 존중한다
])
def test_translation_uses_minimal_thinking_only_where_supported(model, level, expected):
    """영어 질문은 AI를 두 번 부른다. 번역 호출은 생각을 최소로 줄여 빨리 끝낸다 (12-28)."""
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.read().decode()))
        return _reply({"text": "휴학 신청 기간"})

    gen = GeminiGenerator("k", model, "s", client=httpx.Client(transport=httpx.MockTransport(handler)),
                          thinking_level=level)
    assert gen.translate_query("When can I take a leave?") == "휴학 신청 기간"
    gen.generate("질문", [])
    assert bodies[0]["generationConfig"].get("thinkingConfig") == expected
    assert bodies[1]["generationConfig"].get("thinkingConfig") == ({"thinkingLevel": level} if level else None)
