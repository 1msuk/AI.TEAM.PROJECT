"""프롬프트 v3: 소제목·목록으로 정리된 답, '이렇게 이해했어요', '이어서 물어보기' (DCU:AI 참고)."""

from __future__ import annotations

from app.llm import GENERAL, NOT_FOUND, load_prompt, parse_model_answer
from app.service import _same_question

from conftest import USER_A
from test_general_chat import FakeLLM, _service

V3_REPLY = """■ 수강 정정 기간
• 수강 정정 기간은 3월 4일부터 3월 8일까지입니다. [1]
[질문] 2027학년도 1학기 수강 정정 기간
[추천] 수강 정정은 어디서 해? | 수강 취소도 가능해? | 수강신청 학점 한도는?"""


def test_parse_tail_lines():
    out = parse_model_answer(V3_REPLY, 3)
    assert out.found and out.cited == [1]
    assert out.text.startswith("■ 수강 정정 기간") and "[질문]" not in out.text and "[추천]" not in out.text
    assert out.understood == "2027학년도 1학기 수강 정정 기간"
    assert out.followups == ("수강 정정은 어디서 해?", "수강 취소도 가능해?", "수강신청 학점 한도는?")


def test_tail_lines_do_not_break_general_or_not_found():
    nf = parse_model_answer("NOT_FOUND\n[질문] 기숙사 통금\n[추천] 기숙사 신청 기간은? | 기숙사비는?", 2)
    assert nf.mode == NOT_FOUND and nf.text == ""
    gen = parse_model_answer("[일반] 안녕하세요!\n**[질문]** 인사\n[추천]: 휴학 언제야? | 휴학/복학 차이는?", 0)
    assert gen.mode == GENERAL and gen.text == "안녕하세요!" and gen.followups == ("휴학 언제야?", "휴학/복학 차이는?")


def test_v2_style_reply_still_works():
    out = parse_model_answer("수강 정정 기간은 3월 4일부터 3월 8일까지입니다. [1]", 1)
    assert out.found and out.understood == "" and out.followups == ()


def test_service_returns_understood_and_followups(settings):
    svc = _service(settings, FakeLLM(V3_REPLY))
    res = svc.ask(USER_A, "수강 정정 언제야", "school")
    assert res["found"] and res["understood"] == "2027학년도 1학기 수강 정정 기간"
    assert len(res["followups"]) == 3


def test_not_found_hides_followups(settings):
    svc = _service(settings, FakeLLM("NOT_FOUND\n[질문] 기숙사 통금\n[추천] 기숙사 신청 기간은?"))
    res = svc.ask(USER_A, "기숙사 통금 몇 시야?", "school")
    assert res["found"] is False and res["followups"] == []


def test_same_question_is_not_shown():
    assert _same_question("수강 정정 언제야", "수강 정정 언제야?")
    assert not _same_question("2027학년도 수강 정정 기간", "수강 정정 언제야?")


def test_prompt_v3_asks_for_tail_lines(settings):
    prompt = load_prompt(settings.prompts_dir, "v3")
    assert "[질문]" in prompt and "[추천]" in prompt and "■" in prompt


def test_history_is_sent_even_for_non_follow_up_questions(settings):
    seen = {}
    llm = FakeLLM("[일반] 아까 '하이'라고 했어요.")
    original = llm.generate
    llm.generate = lambda q, hits: (seen.update(q=q), original(q, hits))[1]
    svc = _service(settings, llm)
    svc.ask(USER_A, "내가 안녕이라고 말하기 전에 뭐라고 했어", "all",
            history=[{"q": "하이", "a": "안녕하세요!"}, {"q": "너 반말 해봐", "a": "좋아, 편하게 말할게!"}])
    assert "[앞 대화]" in seen["q"] and "사용자: 하이" in seen["q"] and "반말" in seen["q"]


def test_prompt_v3_allows_casual_tone(settings):
    prompt = load_prompt(settings.prompts_dir, "v3")
    assert "반말" in prompt and "말투 요청" in prompt


def test_gemini_retries_when_busy(monkeypatch):
    import httpx
    from app import llm

    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) < 3:
            return httpx.Response(503, json={"error": {"message": "high demand"}})
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "[일반] 안녕하세요!"}]},
                                                         "finishReason": "STOP"}]})

    monkeypatch.setattr(llm, "RETRY_WAITS", (0.0, 0.0))
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)
    gen = llm.GeminiGenerator("k", "m", "s", client=httpx.Client(transport=httpx.MockTransport(handler)))
    out = gen.generate("안녕", [])
    assert out.text == "안녕하세요!" and len(calls) == 3
