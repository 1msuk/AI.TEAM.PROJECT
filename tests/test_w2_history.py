"""W2 대화 기억 (2026-12-21).

화면이 최근 대화를 함께 보내면 "27년도거는?", "근데 아까 그거" 같은 이어지는 질문을 앞 대화와 이어서 이해한다.
서버는 대화를 저장하지 않고, 이어지는 질문일 때만 검색어를 완전한 질문으로 바꾼다.
"""

from __future__ import annotations

import pytest

from app.llm import format_history, parse_model_answer
from app.service import QAService, clean_history, is_follow_up
from app.store import open_store
from app.retriever import BM25Index

from conftest import SAMPLE_DIR, USER_A, headers


class RewritingLLM:
    name = "fake-llm"

    def __init__(self, rewritten: str | Exception = "") -> None:
        self.rewritten, self.rewrites, self.asked, self.files = rewritten, [], None, []

    def rewrite_query(self, question, history):
        self.rewrites.append((question, history))
        if isinstance(self.rewritten, Exception):
            raise self.rewritten
        return self.rewritten

    def generate(self, question, hits):
        self.asked, self.files = question, [h.chunk.filename for h in hits]
        return parse_model_answer("NOT_FOUND", len(hits))


def _service(settings, llm) -> QAService:
    svc = QAService(settings, open_store(settings), BM25Index(), llm)
    svc.ingest_school_dir(SAMPLE_DIR)
    return svc


HISTORY = [{"q": "휴학 신청 기간 알려줘", "a": "휴학은 학기 개시일 전까지 신청합니다."}]


@pytest.mark.parametrize("q", ["27년도거는 아직 없지?", "근데 왜 아까 학점 알고 싶다 할때 안 알려줬어", "전과 아니야?",
                               "2학기는?", "그럼 신청 기간은?", "그거 언제까지야", "계명대는요?"])
def test_detects_follow_up(q):
    assert is_follow_up(q)


@pytest.mark.parametrize("q", ["계명대 휴학 신청 기간 언제야?", "학사경고 기준이 뭐야?", "더 최신 파일 있어?",
                               "어떤걸 물어보면 될까", "성적우수장학금 받을 수 있는 거야?", "장학금 받는 조건"])
def test_standalone_question_is_not_follow_up(q):
    assert not is_follow_up(q)


def test_follow_up_is_rewritten_and_searched(settings):
    llm = RewritingLLM("복학 신청 기간은 언제야?")
    svc = _service(settings, llm)
    svc.ask(USER_A, "그럼 복학은?", "all", history=HISTORY)
    assert llm.rewrites and llm.rewrites[0][1] == HISTORY
    assert "뜻: 복학 신청 기간은 언제야?" in llm.asked and "휴학 신청 기간 알려줘" in llm.asked
    assert llm.files   # 바꾼 질문으로 자료를 찾았다


def test_standalone_question_skips_rewrite(settings):
    llm = RewritingLLM("x")
    svc = _service(settings, llm)
    svc.ask(USER_A, "장학금 신청 기간 알려줘", "all", history=HISTORY)
    # 검색어 재작성은 하지 않는다. 앞 대화는 참고용으로만 덧붙인다 ("내가 뭐라 했어?", 말투 유지용, 12-21)
    assert llm.rewrites == [] and llm.asked.startswith("장학금 신청 기간 알려줘") and "[앞 대화]" in llm.asked


def test_no_history_no_rewrite(settings):
    llm = RewritingLLM("x")
    _service(settings, llm).ask(USER_A, "그럼 복학은?", "all")
    assert llm.rewrites == []


def test_rewrite_failure_falls_back_to_previous_question(settings):
    from app.llm import GenerationError

    llm = RewritingLLM(GenerationError("429"))
    svc = _service(settings, llm)
    r = svc.ask(USER_A, "그거 언제까지야", "all", history=HISTORY)
    assert r["mode"] != "error" and "뜻: 휴학 신청 기간 알려줘 그거 언제까지야" in llm.asked


def test_clean_history_limits_turns_and_length():
    turns = clean_history([{"q": f"질문{i}", "a": "가" * 1000} for i in range(6)] + [{"q": "", "a": "x"}, None])
    assert [t["q"] for t in turns] == ["질문3", "질문4", "질문5"] and len(turns[0]["a"]) == 300
    assert "[마지막 질문]\n그거?" in format_history(turns, "그거?")


def test_api_accepts_history(client):
    r = client.post("/api/ask", headers=headers(), json={"question": "그거 언제까지야", "history": HISTORY})
    assert r.status_code == 200
    too_many = [HISTORY[0]] * 7
    assert client.post("/api/ask", headers=headers(), json={"question": "a", "history": too_many}).status_code == 422


def test_gemini_rewrite_query_sends_history():
    import json

    import httpx

    from app.llm import REWRITE_PROMPT, GeminiGenerator

    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.read().decode())
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [
            {"text": '"계명대 2027학년도 학사일정이 있어?"\n설명'}]}}]})

    gen = GeminiGenerator("k", "m", "system", client=httpx.Client(transport=httpx.MockTransport(handler)))
    out = gen.rewrite_query("27년도거는 아직 없지?", [{"q": "계명대 학사일정 알려줘", "a": "..."}])
    assert out == "계명대 2027학년도 학사일정이 있어?"
    assert seen["body"]["systemInstruction"]["parts"][0]["text"] == REWRITE_PROMPT
    sent = seen["body"]["contents"][0]["parts"][0]["text"]
    assert "사용자: 계명대 학사일정 알려줘" in sent and sent.endswith("27년도거는 아직 없지?")
